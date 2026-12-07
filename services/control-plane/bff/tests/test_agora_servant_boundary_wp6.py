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
def test_ac1_import_closure_has_no_openclaw_mcp_persona_modules():
    """Importing the trading_room + trading_data routers must not load any forbidden module."""
    code = (
        "import sys, json;"
        "import services.control_plane.bff.agora.trading_room.router;"
        "import services.control_plane.bff.agora.trading_data.router;"
        "print(json.dumps(sorted(sys.modules)))"
    )
    out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, check=True)
    loaded = json.loads(out.stdout.strip().splitlines()[-1])
    bad = [m for m in loaded if any(f in m.lower().split("integrations.openclaw.skills.agora.trading_room_workspace")[0]
                                   for f in FORBIDDEN_MODULE_FRAGMENTS)]
    assert bad == [], bad
    # The only OpenClaw-named code allowed is the pure in-process proposal factory skill.
    oc = [m for m in loaded if "openclaw" in m.lower()]
    assert all(m.startswith("integrations.openclaw") and "trading_room_workspace" in m or
               m in ("integrations.openclaw", "integrations.openclaw.skills", "integrations.openclaw.skills.agora")
               for m in oc), oc


@pytest.fixture()
def trace(monkeypatch):
    """Call trace: any network socket, OpenClaw client, or ops call is recorded and fails the test."""
    calls: List[str] = []

    def _deny(name):
        def _f(*a, **k):
            calls.append(name)
            raise AssertionError(f"forbidden boundary crossing: {name}")
        return _f

    monkeypatch.setattr(socket.socket, "connect", _deny("socket.connect"))
    monkeypatch.setattr(socket, "create_connection", _deny("socket.create_connection"))
    from services.control_plane.bff import openclaw_ops_client as oc
    for attr in ("request", "post_json", "get_json", "_request"):
        if hasattr(oc.OpenClawOpsClient, attr):
            monkeypatch.setattr(oc.OpenClawOpsClient, attr, _deny(f"OpenClawOpsClient.{attr}"))
    return calls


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
    assert client.post(f"{A}/assets/{aid}/export", headers=h(**k())).status_code in (200, 403, 409, 422)
    assert client.get(f"{TR}/workspaces/{ws['workspace']['id']}", headers=h()).status_code == 200
    assert trace == []


# ---------------------------------------------------------------- AC2 ----
def _bad_widget(ws: Dict[str, Any]) -> Dict[str, Any]:
    w = sample_widget(ws)
    w["id"] = f"w-{uuid.uuid4().hex[:8]}"
    w["sensitivity"] = "not_a_sensitivity"
    w.pop("registryId", None)
    w["type"] = "definitely_not_registered"
    return w


def _codes(resp) -> List[str]:
    d = resp.json().get("detail") or resp.json().get("error") or resp.json()
    return sorted(map(str, (d.get("details") or d.get("errors") or d.get("validation_errors") or [])
                      if isinstance(d, dict) else []))


def test_ac2_agent_revision_proposal_validates_like_manual_widget_add():
    client, ws = _library_env()
    wsd = ws["workspace"]
    view = wsd["views"][0]
    good = copy.deepcopy(view["widgets"][0])
    bad = _bad_widget(wsd)

    # manual path
    manual = client.post(f"{TR}/workspaces/{wsd['id']}/widgets",
                         headers=h(**{"Idempotency-Key": idem(), "If-Match": ws["etag"]}),
                         json={"viewId": view["id"], "widgetSpec": bad})
    # agent (servant) proposal path with the same invalid spec (id must match target widget)
    bad_for_agent = copy.deepcopy(bad)
    bad_for_agent["id"] = good["id"]
    agent = client.post(f"{TR}/workspaces/{wsd['id']}/widgets/{good['id']}/revision-proposals",
                        headers=h(**{"Idempotency-Key": idem()}),
                        json={"instruction": "x", "rationale": "y", "dataAvailability": "full",
                              "proposedSpec": bad_for_agent})
    assert manual.status_code == agent.status_code == 422, (manual.text, agent.text)
    # identical validator => the schema-level complaint about sensitivity/type is present in both
    for resp in (manual, agent):
        assert "sensitivity" in resp.text and "type" in resp.text


def test_ac2_servant_cannot_mutate_workspace_directly():
    client, ws = _library_env()
    wsd = ws["workspace"]
    r = client.post(f"{TR}/workspaces/{wsd['id']}/widgets",
                    headers=h(**{"Idempotency-Key": idem(), "If-Match": ws["etag"]}),
                    json={"viewId": wsd["views"][0]["id"], "widgetSpec": sample_widget(wsd),
                          "generatedBy": "trading_servant"})
    assert r.status_code >= 400


def test_ac2_proposal_factory_and_route_share_validators():
    """Single validation seam: agent factory (skill) and BFF routes use the same _validate_widget."""
    from services.control_plane.bff.agora.trading_room.routes import common
    from integrations.openclaw.skills.agora.trading_room_workspace import skill
    import inspect
    # The factory is handed the BFF's own _validate_widget (same function manual routes call).
    gen_src = inspect.getsource(common._generate_workspace_proposal)
    assert "validate_widget=lambda widget: _validate_widget(" in gen_src
    assert hasattr(skill, "generate_trading_room_workspace_proposal")
    client, _ = _library_env()
    created = client.post("/bff/agora/strategies/s1/trading-room/proposals",
                          headers=h(**{"Idempotency-Key": idem()}), json={})
    assert created.status_code == 400  # strategyVersion required: same validation as any caller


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
    for body in surfaces:
        assert LEAK_RE.search(body) is None, LEAK_RE.search(body).group(0)


def test_ac3_library_scanner_rejects_internal_identity_in_payloads():
    from services.control_plane.bff.agora.trading_room.library_service import scan_forbidden
    for needle in ("openclaw", "mcp://x", "pantheon-worker-1", "services.control_plane.bff"):
        assert scan_forbidden({"note": needle}), needle
