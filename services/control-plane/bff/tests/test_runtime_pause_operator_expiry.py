"""Real dev-login JWT -> runtime adapter -> internal API -> binding store."""
from __future__ import annotations

import importlib.util
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from services.control_plane.bff.auth.test_dev_approver_governance import owners, login  # noqa: F401
from services.control_plane.bff.command_adapters import runtime_adapter
from services.runtime_manager import RuntimeManagerService
from services.runtime_auth_inbound import AuthError, validate_request_auth

RUNTIME_DIR = Path(__file__).resolve().parents[3] / "runtime-manager"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def pause_world(owners, tmp_path, monkeypatch):
    bff, _, _ = owners
    response = login(bff, "operator_a")
    assert response.status_code == 200, response.text
    token = response.json()["access_token"]
    for suffix in ("SECRET", "ISSUER", "AUDIENCE"):
        import os
        monkeypatch.setenv(f"PANTHEON_RUNTIME_JWT_{suffix}", os.environ[f"PANTHEON_BFF_JWT_{suffix}"])
    monkeypatch.setenv("PANTHEON_RUNTIME_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_INTERNAL_API_URL", "http://internal-api")
    # The runtime-manager Compose service does not set MFA_REQUIRED. Preserve
    # that default; the separate test below exercises the enforced-MFA case.
    monkeypatch.delenv("PANTHEON_RUNTIME_MFA_REQUIRED", raising=False)
    for suffix in ("JWKS_URI", "OIDC_DISCOVERY_URL", "OIDC_ISSUER", "OIDC_AUDIENCE"):
        monkeypatch.delenv(f"PANTHEON_RUNTIME_{suffix}", raising=False)
    internal = _load("paper_pause_internal", RUNTIME_DIR.parent / "control-plane/internal/internal_api.py")
    internal._ensure_runtime_manager_client_imported()
    client = internal._RuntimeManagerClient(allow_local=True)
    service = RuntimeManagerService(store_path=tmp_path / "bindings.json")
    client._local_service = service
    helpers = _load("paper_pause_runtime_helpers", RUNTIME_DIR / "test_runtime_manager.py")
    binding = service.deploy(helpers._valid_deploy_request(
        runtime_id="rt-3252fa75", sponsor_persona_id="persona-6507750312870d03a241",
        metadata={"tenant_id": "tenant-dev"}))
    monkeypatch.setattr(internal, "_get_runtime_manager_client", lambda: client)
    records = []
    monkeypatch.setattr(internal, "_record_command", lambda cid, row: records.append(row))
    monkeypatch.setattr(runtime_adapter, "_get_runtime_manager_client", lambda: client)
    monkeypatch.setattr(runtime_adapter, "_get_read_store", lambda: None)
    requests = []
    flask = internal.app.test_client()

    def http(url, *, method, payload, auth_token, mfa_token):
        requests.append(payload)
        result = flask.post(url[url.index("/api/"):], json=payload,
                            headers={"Authorization": "Bearer " + auth_token})
        assert result.status_code == 202, result.json
        return result.json

    monkeypatch.setattr(runtime_adapter, "http_request_json", http)
    return SimpleNamespace(token=token, service=service, client=client, binding=binding,
                           flask=flask, requests=requests, records=records, helpers=helpers)


def _execute(world, action, **params):
    return runtime_adapter.RuntimeCommandAdapter().execute(
        "cmd-pause-proof", action, {"runtime_id": world.binding.runtime_id, **params},
        auth_token=world.token)


def test_dev_login_pause_without_duration_lasts_until_resume(pause_world):
    w = pause_world
    result = _execute(w, "PausePaperRuntime")
    assert "duration_seconds" not in w.requests[0]
    admission = w.client.get(w.binding.binding_id)["metadata"]["session_admission"]
    assert admission["paused_by"] == "pantheon-dev-operator-a"
    assert admission["paused_at"]
    assert admission["pause_expires_at"] is None
    assert admission["duration_seconds"] is None
    assert admission["pause_policy"] == "until_resume"
    assert result["domain_receipt"]["pause_policy"] == "until_resume"
    assert result["authoritative_readback"]["pause_policy"] == "until_resume"
    assert result["authoritative_readback"]["status"] == "paused"
    assert w.records[-1]["result"]["pause_expires_at"] is None


@pytest.mark.parametrize("params,seconds", [({"duration_seconds": 120}, 120),
                                          ({"bounded_duration_minutes": 2}, 120)])
def test_explicit_duration_retains_expiry_receipt(pause_world, params, seconds):
    w = pause_world
    result = _execute(w, "PausePaperRuntime", **params)
    assert w.requests[0]["duration_seconds"] == seconds
    admission = w.client.get(w.binding.binding_id)["metadata"]["session_admission"]
    assert admission["duration_seconds"] == seconds
    assert admission["pause_expires_at"]
    assert result["domain_receipt"]["pause_expires_at"] == admission["pause_expires_at"]
    assert result["authoritative_readback"]["pause_expires_at"] == admission["pause_expires_at"]


def test_enforced_mfa_rejects_real_dev_login_before_any_binding_write(pause_world, monkeypatch):
    w = pause_world
    monkeypatch.setenv("PANTHEON_RUNTIME_MFA_REQUIRED", "true")
    before = w.client.get(w.binding.binding_id)
    response = w.flask.post(f"/api/internal/v1/runtimes/{w.binding.binding_id}/pause",
                           headers={"Authorization": "Bearer " + w.token}, json={"pause_action": "pause"})
    assert response.status_code == 401
    assert response.json["error"]["code"] == "MFA_REQUIRED"
    assert w.client.get(w.binding.binding_id) == before
    assert w.records == []
    with pytest.raises(AuthError, match="MFA"):
        validate_request_auth(authorization="Bearer " + w.token, mfa_required=True)


@pytest.mark.parametrize("reason", ["market_input_stale", "market_input_unavailable"])
def test_operator_resume_cannot_clear_market_admission_pause(pause_world, reason):
    w = pause_world
    w.service.transition(w.binding.binding_id, "pending_pause", metadata_patch={
        "session_admission": {"reason_code": reason, "paused_at": "2026-12-01T06:30:00Z"}})
    w.service.transition(w.binding.binding_id, "paused")
    before = w.client.get(w.binding.binding_id)
    response = w.flask.post(f"/api/internal/v1/runtimes/{w.binding.binding_id}/pause",
                           headers={"Authorization": "Bearer " + w.token}, json={"pause_action": "resume"})
    assert response.status_code == 409
    assert response.json["error"]["code"] == "MARKET_ADMISSION_PAUSE"
    assert w.client.get(w.binding.binding_id) == before


def test_replacement_resume_is_visible_to_next_producer_read(pause_world, monkeypatch):
    from services.execution.lean_runtime.paper_signal_producer import fetch_eligible_paper_bindings

    w = pause_world
    _execute(w, "PausePaperRuntime")
    result = w.service.replace(w.helpers._valid_replace_request(
        w.binding.binding_id, runtime_id=w.binding.runtime_id,
        sponsor_persona_id=w.binding.metadata["persona_id"], metadata={
            "tenant_id": "tenant-dev", "symbol": "2330.TW",
            "market_data_policy": {"owner": "source-ingest", "contract": "latest_stored_normalized"},
            "object_store": {"openclaw/registry/strategy-alpha/1.0.0/metadata.json": {
                "registry_id": "artifact-beta", "strategy_id": "strategy-alpha",
                "version": "1.0.0", "checksum": "sha256:" + "a" * 64}},
        }))
    child = result["new_binding"]
    fleet = _load("paper_pause_fleet", RUNTIME_DIR / "fleet_desired_state.py")

    def urlopen(request, **kwargs):
        if "/desired-state?" in request.full_url:
            payload = fleet.build_fleet_desired_state(w.client.list_all(), stage_filter="paper").to_dict(include_excluded=True)
        else:
            payload = w.client.get(request.full_url.rsplit("/", 1)[-1])
        return io.BytesIO(json.dumps(payload).encode())

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    fetch = lambda: fetch_eligible_paper_bindings("http://runtime-manager", raise_on_error=True,
                                                now_iso=result["old_binding"]["retired_at"])
    assert not [b for b in fetch() if b["status"] == "active"]
    held = [b for b in fetch() if b["status"] == "paused"]
    assert [b["binding_id"] for b in held] == [child["binding_id"]]
    assert held[0]["metadata"]["operator_pause_window"]["paused_at"]
    _execute(w, "ResumePaperRuntime")
    resumed = w.client.get(child["binding_id"])
    assert resumed["status"] == "active"
    assert resumed["metadata"]["session_admission"]["pause_policy"] is None
    assert [b["binding_id"] for b in fetch() if b["status"] == "active"] == [child["binding_id"]]


def test_operator_window_survives_resume_market_clocks_and_next_pause(pause_world):
    w = pause_world
    _execute(w, "PausePaperRuntime")
    paused = w.client.get(w.binding.binding_id)
    window = paused["metadata"]["operator_pause_window"]
    assert window["paused_at"] == paused["metadata"]["session_admission"]["paused_at"]
    assert window["paused_by"] == "pantheon-dev-operator-a"
    assert window["resumed_at"] is None
    _execute(w, "ResumePaperRuntime")
    resumed = w.client.get(w.binding.binding_id)["metadata"]["operator_pause_window"]
    assert resumed["paused_at"] == window["paused_at"]
    assert resumed["resumed_at"] and resumed["resumed_by"] == "pantheon-dev-operator-a"
    w.service.transition(w.binding.binding_id, "pending_pause", metadata_patch={
        "session_admission": {"reason_code": "market_input_stale", "paused_at": "2026-12-02T05:30:00Z"}})
    w.service.transition(w.binding.binding_id, "paused")
    assert w.client.get(w.binding.binding_id)["metadata"]["operator_pause_window"] == resumed
    _execute(w, "PausePaperRuntime")
    second = w.client.get(w.binding.binding_id)["metadata"]["operator_pause_window"]
    assert second["resumed_at"] is None and second["resumed_by"] is None
    assert second["paused_at"] >= resumed["resumed_at"]
