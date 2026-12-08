"""WP-6 boundary verification: Agora Servant vs Pantheon Persona/OpenClaw/MCP.

Proves (02_SD §7, 03 WP-6, 08 §5):
  AC1 ordinary Widget refresh + Library operations make zero OpenClaw/MCP/Persona-OODA calls;
  AC2 agent-authored proposals pass the same schema validators as manual input;
  AC3 no Pantheon-internal identity leaks into trader-facing recipes/errors/listings.
"""
from __future__ import annotations

import copy
import json
import re
import socket
import subprocess
import sys
import threading
from pathlib import Path
import uuid
from typing import Any, Dict, List

import pytest

from services.control_plane.bff.agora.trading_data.adapters import (
    StrategyPerformanceWidgetAdapter,
    WidgetAdapterRegistry,
)
from services.control_plane.bff.agora.trading_data.models import WidgetDataQueryRequest
from services.control_plane.bff.agora.trading_data.service import TradingDataService
from services.control_plane.bff.agora.trading_room.library_test_support import (
    Clock, NONE_ETAG, h, idem, make_app, make_workspace, sample_widget,
)
from services.control_plane.bff.agora.trading_room.store import TradingRoomStore

A = "/bff/agora/library"
TR = "/bff/agora/trading-room"

# Modules that must never be reachable from the ordinary chart / Library / proposal path.
FORBIDDEN_MODULE_FRAGMENTS = (
    "openclaw_ops_client", "assistant_openclaw_provider", "mcp", "persona_lab",
    "bff.personas", "bff.agora.servant", "bff.assistant", "ooda",
)
# Internal identity tokens that must not surface to traders.
LEAK_RE = re.compile(
    r"openclaw|\bmcp\b|mcp://|pantheon-worker|pantheon_worker|persona_id|servant_persona|ooda|"
    r"services\.control_plane|/api/openclaw|worker[-_]id",
    re.IGNORECASE,
)


# ---------------------------------------------------------------- AC1 ----
# Residual (recorded, not hidden): instantiating the trading_room router imports service.py ->
# strategy_workshop.store, which transitively imports the OpenClaw ops client MODULE. Import is not a
# call; the runtime profile trace below proves it is never invoked. Owner: backend_integration_owner.
KNOWN_TRANSITIVE_IMPORTS = {"services.control_plane.bff.openclaw_ops_client"}
REPO_ROOT = str(Path(__file__).resolve().parents[4])


def test_ac1_import_closure_has_no_openclaw_mcp_persona_modules():
    """Router import + instantiation: only the pure proposal-factory skill and the documented residual load."""
    code = (
        "import sys, json;"
        f"sys.path.insert(0, {REPO_ROOT!r});"
        "import services.control_plane.bff.agora.trading_room.router as tr;"
        "import services.control_plane.bff.agora.trading_data.router;"
        "from services.control_plane.bff.agora.trading_room.library_test_support import make_app;"
        "from services.control_plane.bff.agora.trading_room.store import TradingRoomStore;"
        "make_app(TradingRoomStore());"  # forces create_trading_room_router (lazy service import)
        "print(json.dumps(sorted(sys.modules)))"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    loaded = json.loads(out.stdout.strip().splitlines()[-1])
    pure_skill = lambda m: m.startswith("integrations.openclaw") and (  # noqa: E731
        "trading_room_workspace" in m or m in ("integrations.openclaw", "integrations.openclaw.skills",
                                               "integrations.openclaw.skills.agora"))
    bad = [m for m in loaded if m not in KNOWN_TRANSITIVE_IMPORTS and not pure_skill(m)
           and any(f in m.lower() for f in FORBIDDEN_MODULE_FRAGMENTS)]
    assert bad == [], bad
    # The residual is real and pinned: if it disappears, drop it from KNOWN_TRANSITIVE_IMPORTS.
    assert KNOWN_TRANSITIVE_IMPORTS <= set(loaded)


FORBIDDEN_FILE_FRAGMENTS = ("openclaw_ops_client", "assistant_openclaw_provider", "/agora/servant/",
                            "persona_lab", "/personas/", "/assistant/", "mcp")


@pytest.fixture()
def trace(monkeypatch):
    """Runtime call trace: every Python call is profiled; any frame executing in an OpenClaw/MCP/Persona/
    Servant source file, any socket connect, or any OpenClawOpsClient method call is recorded and fails."""
    calls: List[str] = []

    def _deny(name):
        def _f(*a, **k):
            calls.append(name)
            raise AssertionError(f"forbidden boundary crossing: {name}")
        return _f

    monkeypatch.setattr(socket.socket, "connect", _deny("socket.connect"))
    monkeypatch.setattr(socket, "create_connection", _deny("socket.create_connection"))
    from services.control_plane.bff import openclaw_ops_client as oc
    for attr, val in list(vars(oc.OpenClawOpsClient).items()):
        if callable(val) and not attr.startswith("__"):
            monkeypatch.setattr(oc.OpenClawOpsClient, attr, _deny(f"OpenClawOpsClient.{attr}"))
    monkeypatch.setattr(oc.OpenClawOpsClient, "__init__", _deny("OpenClawOpsClient.__init__"))

    def _prof(frame, event, arg):
        if event == "call":
            fn = frame.f_code.co_filename.replace("\\", "/").lower()
            if any(f in fn for f in FORBIDDEN_FILE_FRAGMENTS) and "/tests/" not in fn \
                    and "test_agora_servant_boundary" not in fn:
                calls.append(f"{fn}:{frame.f_code.co_name}")

    sys.setprofile(_prof)
    threading.setprofile(_prof)
    try:
        yield calls
    finally:
        sys.setprofile(None)
        threading.setprofile(None)


def test_ac1_widget_refresh_never_touches_openclaw(trace):
    class Provider:
        def get_strategy_performance(self, tenant_id, user_id, strategy_id=None):
            return [{"id": "r1", "timestamp": "2026-08-13T11:00:00Z", "return": 0.05}], "2026-08-13T12:00:00Z", False

    reg = WidgetAdapterRegistry()
    reg.register(StrategyPerformanceWidgetAdapter(Provider()))
    svc = TradingDataService(registry=reg, is_live_profile=False)
    for _ in range(3):  # repeated refresh
        res = svc.query_widget_data(
            WidgetDataQueryRequest(tenant_id="t1", user_id="u1", widget_type="strategy_performance",
                                   cutoff="2026-08-13T14:00:00Z"),
            scope_tenant_id="t1", scope_user_id="u1")
        assert res.status == "ok"
    assert trace == []


def _library_env():
    store = TradingRoomStore()
    client = make_app(store, Clock())
    return client, make_workspace(client)


def test_ac1_library_and_workspace_ops_never_touch_openclaw(trace):
    client, ws = _library_env()
    k = lambda: {"Idempotency-Key": idem()}  # noqa: E731
    r = client.post(f"{A}/assets", headers=h(**k()),
                    json={"assetKind": "widget", "title": "W", "payload": sample_widget(ws["workspace"])})
    assert r.status_code == 201, r.text
    aid = r.json()["data"]["asset"]["assetId"]
    assert client.get(f"{A}/assets/{aid}", headers=h()).status_code == 200
    assert client.get(f"{A}/search", headers=h()).status_code == 200
    assert client.get(f"{A}/collections", headers=h()).status_code == 200
    assert client.post(f"{A}/assets/{aid}/export", headers=h(**k())).status_code == 403  # plain trader: no export role
    assert client.get(f"{TR}/workspaces/{ws['workspace']['id']}", headers=h()).status_code == 200
    assert trace == []


def test_ac1_library_publish_install_preview_apply_never_touch_openclaw(trace):
    client, ws = _library_env()
    k = lambda: {"Idempotency-Key": idem()}  # noqa: E731
    r = client.post(f"{A}/assets", headers=h(**k()),
                    json={"assetKind": "widget", "title": "W", "payload": sample_widget(ws["workspace"])})
    assert r.status_code == 201, r.text
    asset, etag = r.json()["data"]["asset"], r.headers["etag"]
    pre = client.post(f"{A}/assets/{asset['assetId']}/publish-preview", headers=h(),
                      json={"targetVisibility": "tenant_published"})
    assert pre.status_code == 200, pre.text
    p = pre.json()["data"]
    rel = client.post(f"{A}/assets/{asset['assetId']}/releases", headers=h(**{**k(), "If-Match": etag}),
                      json={"targetVisibility": "tenant_published", "confirmationToken": p["confirmationToken"],
                            "previewDigest": p["previewDigest"]})
    assert rel.status_code == 201, rel.text
    rid = rel.json()["data"]["release"]["releaseId"]
    pv = client.post(f"{A}/installations/preview", headers=h(**k()),
                     json={"releaseId": rid, "workspaceId": ws["workspace"]["id"]})
    assert pv.status_code == 201, pv.text
    ap = client.post(f"{A}/installations/apply", headers=h(**{**k(), "If-Match": ws["etag"]}),
                     json={"previewId": pv.json()["data"]["previewId"]})
    assert ap.status_code == 200, ap.text
    assert trace == []


def test_ac1_trading_data_http_query_incl_factor_series_never_touches_openclaw(trace):
    """HTTP POST /bff/agora/trading-data/query (strategy_performance + WP-4 factor_series)."""
    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient
    from services.control_plane.bff.agora.trading_data.router import create_trading_data_router
    from services.control_plane.bff.agora.trading_data.factor_series import FactorSeriesWidgetAdapter
    from services.control_plane.bff.agora.trading_data import test_factor_series as tfs

    class Provider:
        def get_strategy_performance(self, tenant_id, user_id, strategy_id=None):
            return [{"id": "r1", "timestamp": "2026-08-13T11:00:00Z", "return": 0.05}], "2026-08-13T12:00:00Z", False

    case = tfs._FIX["cases"][next(iter(tfs._FIX["cases"]))]
    reg = WidgetAdapterRegistry()
    reg.register(StrategyPerformanceWidgetAdapter(Provider()))
    reg.register(FactorSeriesWidgetAdapter(tfs.Rules(case), tfs.Data()))
    svc = TradingDataService(registry=reg, is_live_profile=False)

    def _bff_error(status_code, code, message, reason, **kw):
        return HTTPException(status_code=status_code, detail={"code": str(code), "message": message, "reason": reason})

    app = FastAPI()
    app.include_router(create_trading_data_router(
        extract_identity=lambda auth, **_: {"user_id": "u1", "tenant_id": "t1", "session_id": "s", "roles": []},
        require_read_role=lambda _i: None, bff_error=_bff_error,
        utc_now=lambda: "2026-08-13T14:00:00Z", service=svc))
    client = TestClient(app)
    surfaces = []
    r1 = client.post("/bff/agora/trading-data/query", headers={"Authorization": "Bearer x"},
                     json={"tenant_id": "t1", "user_id": "u1", "widget_type": "strategy_performance",
                           "cutoff": "2026-08-13T14:00:00Z"})
    assert r1.status_code == 200 and r1.json()["data"]["status"] == "ok", r1.text
    r2 = client.post("/bff/agora/trading-data/query", headers={"Authorization": "Bearer x"},
                     json={**tfs._req(case).model_dump(), "tenant_id": "t1", "user_id": "u1"})
    assert r2.status_code == 200, r2.text
    assert r2.json()["data"]["status"] == "ok", r2.text
    assert len(r2.json()["data"]["data"]["points"]) > 0, r2.text
    surfaces += [r1.text, r2.text,
                 client.get("/bff/agora/trading-data/allowlist", headers={"Authorization": "Bearer x"}).text]
    bad = client.post("/bff/agora/trading-data/query", headers={"Authorization": "Bearer x"},
                      json={"tenant_id": "t1", "user_id": "u1", "widget_type": "no_such_widget"})
    surfaces.append(bad.text)
    for body in surfaces:  # AC3 sweep on trading-data query / allowlist / error responses
        assert LEAK_RE.search(body) is None, LEAK_RE.search(body).group(0)
    assert trace == []


def test_ac1_trace_is_not_vacuous(trace):
    """Guard: the tracer really fires if the OpenClaw client is touched."""
    from services.control_plane.bff import openclaw_ops_client as oc
    with pytest.raises(AssertionError):
        oc.OpenClawOpsClient()
    assert trace == ["OpenClawOpsClient.__init__"]
    trace.clear()


# ---------------------------------------------------------------- AC2 ----
def _bad_widget(ws: Dict[str, Any]) -> Dict[str, Any]:
    w = sample_widget(ws)
    w["id"] = f"w-{uuid.uuid4().hex[:8]}"
    w["sensitivity"] = "not_a_sensitivity"
    w.pop("registryId", None)
    w["type"] = "definitely_not_registered"
    return w


def _fresh_widget(ws: Dict[str, Any]) -> Dict[str, Any]:
    w = sample_widget(ws)
    w["id"] = f"w-{uuid.uuid4().hex[:8]}"
    return w


@pytest.mark.parametrize("actor_key,actor", [("initiatedBy", "trading_servant"), ("actorType", "servant"),
                                              ("initiated_by", "ai_servant")])
def test_ac2_servant_cannot_mutate_workspace_directly(actor_key, actor):
    client, ws = _library_env()
    wsd = ws["workspace"]
    view = wsd["views"][0]
    hd = lambda: h(**{"Idempotency-Key": idem(), "If-Match": ws["etag"]})  # noqa: E731
    existing = view["widgets"][0]["id"]

    def _assert_blocked(resp, reason):
        assert resp.status_code == 409, resp.text
        d = resp.json()["detail"]
        assert d["code"] == "OPERATION_NOT_ALLOWED" and d["reason"] == reason, d

    # POST /widgets with a FRESH widget id (so the 409 cannot be the duplicate-id conflict)
    _assert_blocked(client.post(f"{TR}/workspaces/{wsd['id']}/widgets", headers=hd(),
                                json={"viewId": view["id"], "widgetSpec": _fresh_widget(wsd), actor_key: actor}),
                    "servant_direct_widget_patch_not_allowed")
    # actor flag inside the widget spec is also rejected
    spec = _fresh_widget(wsd)
    spec[actor_key] = actor
    _assert_blocked(client.post(f"{TR}/workspaces/{wsd['id']}/widgets", headers=hd(),
                                json={"viewId": view["id"], "widgetSpec": spec}),
                    "servant_direct_widget_patch_not_allowed")
    # PATCH /widgets/{id}
    _assert_blocked(client.patch(f"{TR}/workspaces/{wsd['id']}/widgets/{existing}", headers=hd(),
                                 json={"patch": {"title": "x", actor_key: actor}}),
                    "servant_direct_widget_patch_not_allowed")
    # PATCH /layout (top-level and per-operation)
    op = {"op": "set_view_order", "viewId": view["id"], "order": 1}
    _assert_blocked(client.patch(f"{TR}/workspaces/{wsd['id']}/layout", headers=hd(),
                                 json={"operations": [op], actor_key: actor}),
                    "servant_direct_layout_patch_not_allowed")
    _assert_blocked(client.patch(f"{TR}/workspaces/{wsd['id']}/layout", headers=hd(),
                                 json={"operations": [{**op, actor_key: actor}]}),
                    "servant_direct_layout_patch_not_allowed")
    # control: the identical fresh widget WITHOUT the servant marker is accepted -> the 409s above are actor-driven
    ok = client.post(f"{TR}/workspaces/{wsd['id']}/widgets", headers=hd(),
                     json={"viewId": view["id"], "widgetSpec": _fresh_widget(wsd)})
    assert ok.status_code in (200, 201), ok.text


def _invalid_specs(ws: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    base = sample_widget(ws)
    forbidden = copy.deepcopy(base)
    forbidden["interactions"] = [{"kind": "execute_trade"}]
    source = copy.deepcopy(base)
    source["dataSource"] = "pantheon.internal.secret"
    wtype = copy.deepcopy(base)
    wtype["widgetType"] = "definitely_not_registered"
    return {"forbidden_interaction": forbidden, "data_source": source, "widget_type": wtype,
            "schema": _bad_widget(ws)}


def test_ac2_manual_and_agent_paths_return_identical_validation_errors():
    """Same invalid spec -> same 422 error list from the manual add route and the agent revision-proposal route."""
    client, ws = _library_env()
    wsd = ws["workspace"]
    view = wsd["views"][0]
    target = view["widgets"][0]["id"]
    for name, spec in _invalid_specs(wsd).items():
        manual_spec = copy.deepcopy(spec)
        manual_spec["id"] = f"w-{uuid.uuid4().hex[:8]}"
        manual = client.post(f"{TR}/workspaces/{wsd['id']}/widgets",
                             headers=h(**{"Idempotency-Key": idem(), "If-Match": ws["etag"]}),
                             json={"viewId": view["id"], "widgetSpec": manual_spec})
        agent_spec = copy.deepcopy(spec)
        agent_spec["id"] = target
        agent = client.post(f"{TR}/workspaces/{wsd['id']}/widgets/{target}/revision-proposals",
                            headers=h(**{"Idempotency-Key": idem()}),
                            json={"instruction": "x", "rationale": "y", "dataAvailability": "full",
                                  "proposedSpec": agent_spec})
        assert manual.status_code == agent.status_code == 422, (name, manual.text, agent.text)
        assert _errors(manual) and _errors(manual) == _errors(agent), (name, _errors(manual), _errors(agent))


def _errors(resp) -> List[str]:
    body = resp.json()
    d = body.get("detail", body)
    errs = d.get("details") or d.get("errors") or d.get("validation_errors") or []
    if isinstance(d, dict) and "message" in d and not errs:
        errs = [d["message"]]
    # the two routes label the subject differently ("widget:" vs "proposedSpec:"); the rule text must match
    return sorted(re.sub(r"\b(widget|proposedSpec)\b(?= (has|:))|(widget|proposedSpec):", "<spec>", str(e)) for e in errs)


_PROPOSAL_BASE = dict(strategy_id="s1", strategy_version="V4", proposal_id="p1", now="2026-12-07T00:00:00Z",
                      personalization_hints={}, evidence_refs=[], data_freshness={}, trading_room_ready=True)


def test_ac2_agent_proposal_factory_enforces_registry_renderer_and_entitlement():
    """_generate_workspace_proposal (the agent proposal path) enforces the same gates as the manual routes."""
    from services.control_plane.bff.agora.trading_room.routes import common
    ok = common._generate_workspace_proposal(**_PROPOSAL_BASE)
    assert ok.status == "completed" and ok.validation_errors == []
    # every widget the factory emits passes the manual validator (same function)
    for v in ok.proposal["views"]:
        for w in v["widgets"]:
            assert common._validate_widget(copy.deepcopy(w), now=_PROPOSAL_BASE["now"]) == []
    unknown = common._generate_workspace_proposal(**_PROPOSAL_BASE, registry_version="nope.v9")
    assert unknown.status == "blocked" and unknown.proposal is None
    assert common._validate_widget(sample_widget(_library_env()[1]["workspace"]),
                                   now=_PROPOSAL_BASE["now"], registry_version="nope.v9") == [
        "widget: unsupported registry_version 'nope.v9'"]
    drift = common._generate_workspace_proposal(**_PROPOSAL_BASE, registry_checksum="sha256:bad")
    assert drift.status == "blocked" and "registry_checksum mismatch" in drift.blocking_reasons[0]
    denied = common._generate_workspace_proposal(**_PROPOSAL_BASE, allowed_data_sources=[])
    assert denied.status == "blocked" and denied.proposal is None
    assert {r["state"] for r in denied.resolution_states} == {"denied_data_source"}
    renderer = common._generate_workspace_proposal(**_PROPOSAL_BASE, supported_renderers=["__none__"])
    assert renderer.status == "blocked"
    assert {r["state"] for r in renderer.resolution_states} == {"unsupported_renderer"}
    # factory is handed the BFF's own validator (single seam)
    import inspect
    assert "validate_widget=lambda widget: _validate_widget(" in inspect.getsource(common._generate_workspace_proposal)


def test_ac2_proposal_route_requires_strategy_version_and_isolates_users():
    client, ws = _library_env()
    created = client.post("/bff/agora/strategies/s1/trading-room/proposals",
                          headers=h(**{"Idempotency-Key": idem()}), json={})
    assert created.status_code == 400
    wid = ws["workspace"]["id"]
    assert client.get(f"{TR}/workspaces/{wid}", headers=h("u2")).status_code in (403, 404)
    assert client.get(f"{TR}/workspaces/{wid}", headers=h("u1", "t2")).status_code in (403, 404)


def test_ac2_library_entitlement_fn_enforced_on_install_and_isolated():
    box = [None]
    client = make_app(TradingRoomStore(), Clock(), entitlement_fn=lambda t, u: box[0](t, u) if box[0] else None)
    ws = make_workspace(client)
    k = lambda: {"Idempotency-Key": idem()}  # noqa: E731
    r = client.post(f"{A}/assets", headers=h(**k()),
                    json={"assetKind": "widget", "title": "W", "payload": sample_widget(ws["workspace"])})
    asset, etag = r.json()["data"]["asset"], r.headers["etag"]
    p = client.post(f"{A}/assets/{asset['assetId']}/publish-preview", headers=h(),
                    json={"targetVisibility": "tenant_published"}).json()["data"]
    rel = client.post(f"{A}/assets/{asset['assetId']}/releases", headers=h(**{**k(), "If-Match": etag}),
                      json={"targetVisibility": "tenant_published", "confirmationToken": p["confirmationToken"],
                            "previewDigest": p["previewDigest"]}).json()["data"]["release"]
    body = {"releaseId": rel["releaseId"], "workspaceId": ws["workspace"]["id"]}
    assert client.post(f"{A}/installations/preview", headers=h(**k()), json=body).json()["data"]["canActivate"] is True
    box[0] = lambda t, u: set()  # no entitled data sources
    pv = client.post(f"{A}/installations/preview", headers=h(**k()), json=body)
    assert pv.status_code == 201 and pv.json()["data"]["canActivate"] is False
    assert pv.json()["data"]["missingDependencies"][0]["reason"] == "library_source_entitlement_missing"
    ap = client.post(f"{A}/installations/apply", headers=h(**{**k(), "If-Match": ws["etag"]}),
                     json={"previewId": pv.json()["data"]["previewId"]})
    assert ap.status_code == 422 and ap.json()["detail"]["reason"] == "library_source_entitlement_missing"
    # cross-tenant / cross-user isolation of the workspace the install targets
    x = client.post(f"{A}/installations/preview", headers=h("u1", "t2", **k()), json=body)
    assert x.status_code == 403
    private = client.post(f"{A}/assets", headers=h(**k()),
                          json={"assetKind": "widget", "title": "P", "payload": sample_widget(ws["workspace"])})
    pid = private.json()["data"]["asset"]["assetId"]  # never published: private to u1
    assert client.get(f"{A}/assets/{pid}", headers=h("u2")).status_code == 404
    assert client.get(f"{A}/assets/{pid}", headers=h("u1", "t2")).status_code == 404


# ---------------------------------------------------------------- AC3 ----
def test_ac3_no_internal_identity_in_trader_facing_payloads():
    client, ws = _library_env()
    wsd = ws["workspace"]
    surfaces = [json.dumps(wsd)]
    r = client.post(f"{A}/assets", headers=h(**{"Idempotency-Key": idem()}),
                    json={"assetKind": "widget", "title": "W", "payload": sample_widget(wsd)})
    surfaces.append(r.text)
    surfaces.append(client.get(f"{A}/search", headers=h()).text)
    surfaces.append(client.get(f"{A}/collections", headers=h()).text)
    # error surfaces
    surfaces.append(client.get(f"{TR}/workspaces/does-not-exist", headers=h()).text)
    surfaces.append(client.post(f"{A}/assets", headers=h(**{"Idempotency-Key": idem()}), json={}).text)
    surfaces.append(client.post("/bff/agora/strategies/s1/trading-room/proposals",
                                headers=h(**{"Idempotency-Key": idem()}), json={}).text)
    # proposal responses (accepted + factory-blocked) and Library publish / install / export payloads
    created = client.post("/bff/agora/strategies/s1/trading-room/proposals",
                          headers=h(**{"Idempotency-Key": idem()}), json={"strategyVersion": "V4"})
    surfaces.append(created.text)
    from services.control_plane.bff.agora.trading_room.routes import common
    for kw in ({}, {"registry_version": "nope.v9"}, {"allowed_data_sources": []}, {"supported_renderers": ["__none__"]}):
        res = common._generate_workspace_proposal(**_PROPOSAL_BASE, **kw)
        surfaces.append(json.dumps(res.proposal, default=str))
        surfaces.append(json.dumps(res.blocking_reasons + res.validation_errors + res.resolution_states, default=str))
    aid = r.json()["data"]["asset"]["assetId"]
    pre = client.post(f"{A}/assets/{aid}/publish-preview", headers=h(), json={"targetVisibility": "tenant_published"})
    surfaces.append(pre.text)
    p = pre.json()["data"]
    rel = client.post(f"{A}/assets/{aid}/releases",
                      headers=h(**{"Idempotency-Key": idem(), "If-Match": r.headers["etag"]}),
                      json={"targetVisibility": "tenant_published", "confirmationToken": p["confirmationToken"],
                            "previewDigest": p["previewDigest"]})
    assert rel.status_code == 201, rel.text
    surfaces.append(rel.text)
    pv = client.post(f"{A}/installations/preview", headers=h(**{"Idempotency-Key": idem()}),
                     json={"releaseId": rel.json()["data"]["release"]["releaseId"], "workspaceId": wsd["id"]})
    surfaces.append(pv.text)
    ap = client.post(f"{A}/installations/apply", headers=h(**{"Idempotency-Key": idem(), "If-Match": ws["etag"]}),
                     json={"previewId": pv.json()["data"]["previewId"]})
    assert ap.status_code == 200, ap.text
    surfaces.append(ap.text)
    surfaces.append(client.post(f"{A}/assets/{aid}/export", headers=h(**{"Idempotency-Key": idem()})).text)
    for body in surfaces:
        assert LEAK_RE.search(body) is None, LEAK_RE.search(body).group(0)


def test_ac3_library_scanner_rejects_internal_identity_in_payloads():
    from services.control_plane.bff.agora.trading_room.library_service import scan_forbidden
    for needle in ("openclaw", "mcp://x", "pantheon-worker-1", "services.control_plane.bff"):
        assert scan_forbidden({"note": needle}), needle
