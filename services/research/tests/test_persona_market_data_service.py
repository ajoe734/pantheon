"""PERSONA-TOOL-R1-MCP-RUNTIME-AND-PROBES-20261208 AC1: market snapshot reads run in the pyarrow owner container."""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

import pytest
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[3]
TOKEN = "market-service-token-0123456789"
sys.path.insert(0, str(REPO_ROOT / "services" / "openclaw-gateway-adapter"))
import persona_tool_broker as ptb  # noqa: E402


@pytest.fixture
def research(tmp_path):
    env = {"RESEARCH_ORCHESTRATOR_DATA_DIR": str(tmp_path / "r"), "ALPHA_REPLICATION_DATA_DIR": str(tmp_path / "a"),
           "PERSONA_MARKET_DATA_SERVICE_TOKEN": TOKEN, "GOVERNED_MARKET_STORE_ROOT": str(tmp_path / "store")}
    name = "research_main_market_service"
    with mock.patch.dict(os.environ, env):
        spec = importlib.util.spec_from_file_location(name, REPO_ROOT / "services/research/main.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        yield module, TestClient(module.app)


BODY = {"instruments": ["2330"], "tenant_id": "t1", "entitled_scopes": ["tw_daily_bars"], "owner_approved": True,
        "purpose": "hypothesis_evaluation"}
AUTH = {"Authorization": f"Bearer {TOKEN}"}
URL = "/internal/persona-market-data/v1/snapshot"


def test_route_requires_token_and_rejects_unlisted_keys(research):
    _, client = research
    assert client.post(URL, json=BODY).status_code == 401
    assert client.post(URL, json=BODY, headers={"Authorization": "Bearer wrong"}).status_code == 401
    forged = client.post(URL, json={**BODY, "root": "/etc", "env": {}}, headers=AUTH)
    assert forged.status_code == 422 and forged.json()["code"] == "market_data_request_keys_forbidden"


def test_route_fails_closed_unconfigured_and_maps_owner_errors(research, monkeypatch):
    module, client = research
    monkeypatch.delenv("PERSONA_MARKET_DATA_SERVICE_TOKEN")
    assert client.post(URL, json=BODY, headers=AUTH).status_code == 503
    monkeypatch.setenv("PERSONA_MARKET_DATA_SERVICE_TOKEN", TOKEN)
    from services.research import governed_market_dataset as gmd

    def refuse(**kwargs):
        raise gmd.GovernedMarketDatasetError("data_entitlement_denied", "scope missing", source_gap=True,
                                             missing_fields=["volume"], recommended_gap_type="source_or_entitlement_gap")

    monkeypatch.setattr(gmd, "read_governed_market_snapshot", refuse)
    out = client.post(URL, json=BODY, headers=AUTH)
    assert out.status_code == 422
    assert out.json()["code"] == "data_entitlement_denied" and out.json()["missing_fields"] == ["volume"]


def _serve(client):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            resp = client.post(self.path, content=raw, headers={k: v for k, v in self.headers.items()
                                                                if k.lower() in {"authorization", "content-type"}})
            self.send_response(resp.status_code)
            self.end_headers()
            self.wfile.write(resp.content)

        def log_message(self, *a):  # noqa: D401
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_adapter_http_reader_round_trips_success_refusal_and_auth_failure(research, monkeypatch):
    from services.research import governed_market_dataset as gmd

    _, client = research
    calls = []

    def ok(**kwargs):
        calls.append(kwargs)
        return {"schema_version": "governed_market_snapshot.v1", "snapshot_id": "s1", "rows": []}

    monkeypatch.setattr(gmd, "read_governed_market_snapshot", ok)
    server = _serve(client)
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        cfg = ptb.BrokerConfig(enabled=True, token="t", market_data_service_url=url, market_data_service_token=TOKEN)
        get = ptb.http_market_data_get(cfg)
        out = get(instruments=["2330"], tenant_id="t1", entitled_scopes=["x"], owner_approved=True,
                  purpose="hypothesis_evaluation", as_of=None)
        assert out["snapshot_id"] == "s1" and calls[0]["root"].endswith("store") and "as_of" not in calls[0]

        def refuse(**kwargs):
            raise gmd.GovernedMarketDatasetError("snapshot_not_reproducible", "drift")

        monkeypatch.setattr(gmd, "read_governed_market_snapshot", refuse)
        with pytest.raises(ptb.RemoteMarketDataError) as err:
            get(instruments=["2330"], tenant_id="t1", entitled_scopes=["x"], owner_approved=True, purpose="p")
        assert err.value.code == "snapshot_not_reproducible"

        bad = ptb.http_market_data_get(ptb.BrokerConfig(enabled=True, token="t", market_data_service_url=url, market_data_service_token="nope"))
        with pytest.raises(ptb.MarketDataCallError) as auth:
            bad(instruments=["2330"], tenant_id="t1", entitled_scopes=["x"], owner_approved=True, purpose="p")
        assert auth.value.reason == "market_data_service_auth_failed"
    finally:
        server.shutdown()
    dead = ptb.http_market_data_get(ptb.BrokerConfig(enabled=True, token="t", market_data_service_url="http://127.0.0.1:9", market_data_service_token=TOKEN))
    with pytest.raises(ptb.MarketDataCallError) as unreachable:
        dead(instruments=["2330"], tenant_id="t1", entitled_scopes=["x"], owner_approved=True, purpose="p")
    assert unreachable.value.reason == "market_data_service_unreachable"
