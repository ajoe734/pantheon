"""Focused unit tests for services/openclaw-gateway-adapter/tests/persona_tool_runtime_schema_probe.py."""

from __future__ import annotations

import importlib.util
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Tuple

import pytest

_PROBE_PATH = Path(__file__).resolve().with_name("persona_tool_runtime_schema_probe.py")
_PROBE_SPEC = importlib.util.spec_from_file_location("persona_tool_runtime_schema_probe", _PROBE_PATH)
assert _PROBE_SPEC is not None and _PROBE_SPEC.loader is not None
probe = importlib.util.module_from_spec(_PROBE_SPEC)
_PROBE_SPEC.loader.exec_module(probe)

SHA_BACKEND = "a" * 40
SHA_FRONTEND = "b" * 40
IMG_DIGEST = "sha256:" + "c" * 64


def _start_stub_server(
    handler_fn: Callable[[str, Dict[str, str]], Tuple[int, Any]],
) -> tuple[ThreadingHTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args: Any) -> None:
            return

        def do_GET(self) -> None:  # noqa: N802
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            status, payload = handler_fn(self.path, hdrs)
            raw = payload.encode("utf-8") if isinstance(payload, str) else json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{port}"


def _sample_recall_schema() -> Dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "bank": {"type": "string", "enum": ["own", "institutional"]},
            "query": {"type": "string", "minLength": 1, "maxLength": 1000},
        },
        "required": ["bank", "query"],
    }


def _valid_session_snapshot(*, version: str = "1.0.0") -> Dict[str, Any]:
    schema = _sample_recall_schema()
    digest = probe._canonical_digest(schema)
    return {
        "schema_version": "pantheon.persona.capability_snapshot.v1",
        "snapshot_id": "snap-pilot-live-1",
        "persona_id": "persona-alpha",
        "tenant_id": "tenant-alpha",
        "run_ref": "ptr-live-001",
        "purpose": "daily_cycle",
        "profile_revision": "persona-tool-profile-v2:live",
        "runtime": {"deployed_version": "2026.7.1"},
        "owner_status": "ok",
        "gateway_status": "ok",
        "catalog_status": "partial",
        "effective": [
            {
                "capability_id": "persona_memory_recall",
                "invocable": True,
                "availability_status": "verified",
                "server_id": "pantheon-persona-tools",
                "version": version,
                "schema_digest": digest,
                "schema_provenance": "llm_input_observed",
                "schema_transformed": False,
            },
            {
                "capability_id": "persona_capability_snapshot",
                "invocable": True,
                "availability_status": "verified",
                "server_id": "pantheon-persona-tools",
                "version": version,
                "schema_digest": "sha256:" + "d" * 64,
                "schema_provenance": "llm_input_observed",
                "schema_transformed": False,
            },
        ],
        "unknown_or_degraded": [
            {
                "capability_id": "read",
                "invocable": False,
                "availability_status": "unknown",
                "reason": "runtime_identity_unverified",
            }
        ],
        "schema_lookup": {
            "status": "found",
            "capability_id": "persona_memory_recall",
            "server_id": "pantheon-persona-tools",
            "version": version,
            "schema_digest": digest,
            "schema_provenance": "llm_input_observed",
            "schema_transformed": False,
            "schema": schema,
        },
    }


def _valid_owner_readback() -> Dict[str, Any]:
    return {
        "persona_id": "persona-alpha",
        "snapshot_id": "snap-pilot-live-1",
        "status": "allowed",
        "access_status": "active",
        "executable": True,
        "profile_revision": "persona-tool-profile-v2:live",
        "effective_tools": [
            "read",
            "persona_memory_recall",
            "persona_mental_model_read",
            "persona_capability_snapshot",
            "persona_proposal_submit",
        ],
    }


def _clear_probe_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.startswith(("PANTHEON_DEV_", "PANTHEON_EXPECTED_", "PANTHEON_HOSTED_", "ACCEPTANCE_")) or key in {
            "PANTHEON_PERSONA_SERVICE_TOKEN",
            "PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN",
        }:
            monkeypatch.delenv(key, raising=False)


def test_probe_repo_root_and_plugin_dir_resolve_cleanly() -> None:
    assert (probe.REPO_ROOT / "services" / "openclaw-gateway-adapter" / "persona_tool_broker.py").is_file()
    assert (probe.PLUGIN_DIR / "package.json").is_file()


def test_hosted_readonly_skips_when_unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_probe_env(monkeypatch)
    code, report = probe.run_hosted_readonly()
    assert code == 77
    assert report["status"] == "skipped"
    assert report["failures"] == []
    assert "bff_url" in report["missing_required_evidence"]
    assert "session_snapshot_evidence" in report["missing_required_evidence"]


def test_hosted_readonly_fails_on_reviewer_repro_stale_bff_and_fe_503(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_probe_env(monkeypatch)

    def routes(path: str, _hdrs: Dict[str, str]) -> Tuple[int, Any]:
        if path == "/bff/version":
            return 200, {
                "service": "operator-bff",
                "version": "old-unrelated",
                "source_commit_sha": "old-unrelated",
                "source_commit_known": True,
            }
        if path == "/deployment.json":
            return 503, {"error": "service unavailable"}
        return 404, {"error": "not found"}

    srv, base = _start_stub_server(routes)
    try:
        # Exact reviewer repro: BFF 200 version=old-unrelated + configured FE deployment.json 503.
        code, report = probe.run_hosted_readonly(bff_url=base, fe_url=base)
        assert code == 1
        assert report["status"] == "failed"
        assert "fe_deployment_http_error:503" in report["failures"]

        # With expected backend SHA also set, both mismatches are reported.
        code2, report2 = probe.run_hosted_readonly(
            bff_url=base,
            fe_url=base,
            expected_backend_sha=SHA_BACKEND,
        )
        assert code2 == 1
        assert any(f.startswith("bff_backend_sha_mismatch:") for f in report2["failures"])
        assert "fe_deployment_http_error:503" in report2["failures"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_hosted_readonly_never_passes_on_version_only_http_200(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_probe_env(monkeypatch)

    def routes(path: str, _hdrs: Dict[str, str]) -> Tuple[int, Any]:
        if path == "/bff/version":
            return 200, {
                "service": "operator-bff",
                "version": "0.2.0",
                "source_commit_sha": SHA_BACKEND,
                "commit": SHA_BACKEND,
                "source_commit_known": True,
                "image_digest": IMG_DIGEST,
            }
        if path == "/deployment.json":
            return 200, {
                "deploymentState": "accepted",
                "bffCommit": SHA_BACKEND,
                "frontendSha": SHA_FRONTEND,
            }
        return 404, {}

    srv, base = _start_stub_server(routes)
    try:
        code, report = probe.run_hosted_readonly(
            bff_url=base,
            fe_url=base,
            expected_backend_sha=SHA_BACKEND,
            expected_frontend_sha=SHA_FRONTEND,
            expected_bff_image_digest=IMG_DIGEST,
        )
        assert code == 77
        assert report["status"] == "skipped"
        assert report["failures"] == []
        assert "session_snapshot_evidence" in report["missing_required_evidence"]
        assert "owner_snapshot_readback" in report["missing_required_evidence"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_hosted_readonly_fails_on_served_identity_mismatches(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_probe_env(monkeypatch)

    state: Dict[str, Any] = {
        "bff": {
            "service": "operator-bff",
            "source_commit_sha": SHA_BACKEND,
            "source_commit_known": True,
            "image_digest": IMG_DIGEST,
        },
        "fe": {
            "deploymentState": "candidate",
            "bffCommit": "9" * 40,
            "frontendSha": "8" * 40,
        },
    }

    def routes(path: str, _hdrs: Dict[str, str]) -> Tuple[int, Any]:
        if path == "/bff/version":
            return 200, state["bff"]
        if path == "/deployment.json":
            return 200, state["fe"]
        return 404, {}

    srv, base = _start_stub_server(routes)
    try:
        code, report = probe.run_hosted_readonly(
            bff_url=base,
            fe_url=base,
            expected_backend_sha=SHA_BACKEND,
            expected_frontend_sha=SHA_FRONTEND,
            expected_bff_image_digest="sha256:" + "f" * 64,
        )
        assert code == 1
        assert report["status"] == "failed"
        assert any(f.startswith("bff_image_digest_mismatch:") for f in report["failures"])
        assert any(f.startswith("fe_deployment_state_unaccepted:") for f in report["failures"])
        assert any(f.startswith("served_pair_backend_sha_mismatch:") for f in report["failures"])
        assert any(f.startswith("fe_expected_frontend_sha_mismatch:") for f in report["failures"])
    finally:
        srv.shutdown()
        srv.server_close()


def test_hosted_readonly_passes_with_full_served_identity_session_owner_and_broker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_probe_env(monkeypatch)
    snap_path = tmp_path / "session-snapshot.json"
    snap_path.write_text(json.dumps(_valid_session_snapshot()), encoding="utf-8")

    persona_secret = "secret-persona-token-do-not-echo"
    adapter_secret = "secret-adapter-token-do-not-echo"

    def routes(path: str, hdrs: Dict[str, str]) -> Tuple[int, Any]:
        if path == "/bff/version":
            return 200, {
                "service": "operator-bff",
                "version": "0.2.0",
                "source_commit_sha": SHA_BACKEND,
                "commit": SHA_BACKEND,
                "source_commit_known": True,
                "image_digest": IMG_DIGEST,
                "environment": "dev",
            }
        if path == "/deployment.json":
            return 200, {
                "deploymentState": "accepted",
                "bffCommit": SHA_BACKEND,
                "frontendSha": SHA_FRONTEND,
            }
        if path.startswith("/api/personas/persona-alpha/action-capability"):
            if hdrs.get("authorization") != f"Bearer {persona_secret}" or hdrs.get("x-tenant-id") != "tenant-alpha":
                return 403, {"detail": "unauthorized"}
            return 200, _valid_owner_readback()
        if path == "/api/openclaw-adapter/agents/persona-tools/runs/ptr-live-001":
            if hdrs.get("x-pantheon-service-token") != adapter_secret:
                return 403, {"detail": "unauthorized"}
            return 200, {
                "status": "ok",
                "record": {
                    "run_ref": "ptr-live-001",
                    "persona_id": "persona-alpha",
                    "tenant_id": "tenant-alpha",
                    "snapshot_id": "snap-pilot-live-1",
                    "purpose": "daily_cycle",
                },
            }
        return 404, {"error": "not found"}

    srv, base = _start_stub_server(routes)
    try:
        code, report = probe.run_hosted_readonly(
            bff_url=base,
            fe_url=base,
            expected_backend_sha=SHA_BACKEND,
            expected_frontend_sha=SHA_FRONTEND,
            expected_bff_image_digest=IMG_DIGEST,
            expected_plugin_version="1.0.0",
            session_snapshot_file=str(snap_path),
            persona_api_url=base,
            persona_auth_token=persona_secret,
            adapter_url=base,
            adapter_service_token=adapter_secret,
        )
        assert code == 0, report
        assert report["status"] == "passed"
        assert report["failures"] == []
        assert report["missing_required_evidence"] == []
        assert report["session_runtime_evidence"]["loaded_plugin_version"] == "1.0.0"
        assert report["session_runtime_evidence"]["server_id"] == "pantheon-persona-tools"
        assert report["owner_snapshot_readback"]["snapshot_id"] == "snap-pilot-live-1"
        assert report["broker_run_readback"]["snapshot_id"] == "snap-pilot-live-1"
        serialized = json.dumps(report)
        assert persona_secret not in serialized
        assert adapter_secret not in serialized
    finally:
        srv.shutdown()
        srv.server_close()


def test_hosted_readonly_fails_on_tampered_session_schema_and_owner_mismatch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_probe_env(monkeypatch)
    bad_snap = _valid_session_snapshot(version="1.0.0")
    bad_snap["schema_lookup"]["schema_digest"] = "sha256:" + "0" * 64
    bad_snap["effective"][0]["schema_provenance"] = "tool_factory_registered"
    bad_snap["effective"].append(
        {
            "capability_id": "read",
            "invocable": True,
            "availability_status": "verified",
            "server_id": "core",
            "version": "1.0.0",
            "schema_digest": "sha256:" + "1" * 64,
            "schema_provenance": "llm_input_observed",
            "schema_transformed": False,
        }
    )
    snap_path = tmp_path / "bad-session.json"
    snap_path.write_text(json.dumps(bad_snap), encoding="utf-8")

    bad_owner = _valid_owner_readback()
    bad_owner["snapshot_id"] = "snap-other-mismatch"
    bad_owner["executable"] = False
    bad_owner["access_status"] = "revoked"
    owner_path = tmp_path / "bad-owner.json"
    owner_path.write_text(json.dumps(bad_owner), encoding="utf-8")

    def routes(path: str, _hdrs: Dict[str, str]) -> Tuple[int, Any]:
        if path == "/bff/version":
            return 200, {"source_commit_sha": SHA_BACKEND, "source_commit_known": True}
        return 404, {}

    srv, base = _start_stub_server(routes)
    try:
        code, report = probe.run_hosted_readonly(
            bff_url=base,
            expected_backend_sha=SHA_BACKEND,
            expected_plugin_version="1.0.1",
            session_snapshot_file=str(snap_path),
            owner_snapshot_file=str(owner_path),
        )
        assert code == 1
        assert report["status"] == "failed"
        assert any(f.startswith("schema_lookup_digest_mismatch:") for f in report["failures"])
        assert any(f.startswith("session_snapshot_unverified_provenance:persona_memory_recall:") for f in report["failures"])
        assert "session_snapshot_core_tool_falsely_verified:read" in report["failures"]
        assert any(f.startswith("session_snapshot_plugin_version_mismatch:") for f in report["failures"])
        assert any(f.startswith("owner_session_snapshot_mismatch:") for f in report["failures"])
        assert "owner_readback_access_revoked" in report["failures"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_hosted_readonly_fails_on_owner_http_503_and_broker_snapshot_mismatch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_probe_env(monkeypatch)
    snap_path = tmp_path / "session.json"
    snap_path.write_text(json.dumps(_valid_session_snapshot()), encoding="utf-8")

    def routes(path: str, _hdrs: Dict[str, str]) -> Tuple[int, Any]:
        if path == "/bff/version":
            return 200, {"source_commit_sha": SHA_BACKEND, "source_commit_known": True}
        if path.startswith("/api/personas/persona-alpha/action-capability"):
            return 503, {"detail": "owner down"}
        if path == "/api/openclaw-adapter/agents/persona-tools/runs/ptr-live-001":
            return 200, {
                "status": "ok",
                "record": {
                    "run_ref": "ptr-live-001",
                    "persona_id": "persona-alpha",
                    "tenant_id": "tenant-alpha",
                    "snapshot_id": "snap-wrong-in-broker",
                    "purpose": "daily_cycle",
                },
            }
        return 404, {}

    srv, base = _start_stub_server(routes)
    try:
        code, report = probe.run_hosted_readonly(
            bff_url=base,
            expected_backend_sha=SHA_BACKEND,
            session_snapshot_file=str(snap_path),
            persona_api_url=base,
            persona_auth_token="tok",
            adapter_url=base,
        )
        assert code == 1
        assert report["status"] == "failed"
        assert "owner_readback_http_error:503" in report["failures"]
        assert any(f.startswith("adapter_run_snapshot_mismatch:") for f in report["failures"])
    finally:
        srv.shutdown()
        srv.server_close()


def test_readonly_native_spawn_requires_described_schema_and_separate_core_identity():
    snap = _valid_session_snapshot()
    schema = {"type": "object", "required": ["task"],
              "properties": {"task": {"type": "string"}, "agentId": {"type": "string"}}}
    identity = {"capability_id": "sessions_spawn", "server_id": "openclaw-gateway-core", "version": "2026.7.1",
                "schema_digest": probe._canonical_digest(schema), "schema_provenance": "tool_describe_observed"}
    spawn = {**identity, "invocable": True, "availability_status": "verified",
             "approved_child_agent_id": "persona-alpha-research-child"}
    snap["effective"].append(spawn)
    assert "schema_lookup_native_spawn_required" in probe._validate_session_snapshot(snap)[1]
    snap["schema_lookup"] = {**identity, "status": "found", "schema": schema}
    summary, errors = probe._validate_session_snapshot(snap)
    assert not errors and summary["loaded_plugin_version"] == "1.0.0"
    assert summary["server_id"] == "openclaw-gateway-core"
    owner = _valid_owner_readback()
    assert "owner_native_spawn_not_authorized" in probe._validate_owner_readback(owner, session_summary=summary)[1]
    owner["effective_tools"] += ["sessions_spawn", "tool_call", "tool_describe"]
    assert not probe._validate_owner_readback(owner, session_summary=summary)[1]
    for key, value in (("version", "1.0.0"), ("schema_provenance", "llm_input_observed"),
                       ("server_id", "pantheon-persona-tools"), ("approved_child_agent_id", "other-child"),
                       ("schema_digest", "sha256:" + "0" * 64), ("capability_id", "sessions_yield")):
        snap["effective"][-1] = {**spawn, key: value}
        assert probe._validate_session_snapshot(snap)[1], key
    snap["effective"] = [spawn]
    assert not probe._validate_session_snapshot(snap)[1]
    schema["properties"]["agentId"]["type"] = "number"
    assert "schema_lookup_native_spawn_unverified" in probe._validate_session_snapshot(snap)[1]
