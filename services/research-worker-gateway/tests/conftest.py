"""Gateway auth is fail-closed (R2): tests run with a service token and send it by default.

Tests that exercise missing/wrong credentials set ``client._rwg_no_default_auth = True``.
The Source-owner governed verifier is stubbed (matching digest ``sha256:aaaa...``) so
ordinary dispatch tests do not need a real market store; forged-input tests override it.
"""
from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

SERVICE_TOKEN = "rwg-test-service-token"
STUB_OWNER_DIGEST = "sha256:" + "a" * 64


@pytest.fixture(autouse=True)
def _gateway_service_token(monkeypatch):
    monkeypatch.setenv("RESEARCH_WORKER_GATEWAY_AUTH_TOKEN", SERVICE_TOKEN)
    try:
        import services.research.governed_market_dataset as gmd

        monkeypatch.setattr(gmd, "snapshot_manifest_digest", lambda *a, **k: STUB_OWNER_DIGEST)
        monkeypatch.setattr(gmd, "verify_series_bound_to_owner_bars", lambda *a, **k: None)
    except Exception:  # noqa: BLE001 - optional deps absent: verifier then fails closed
        pass
    original = TestClient.request

    def _request(self, method, url, **kwargs):
        headers = dict(kwargs.pop("headers", None) or {})
        if not getattr(self, "_rwg_no_default_auth", False) and not any(k.lower() == "authorization" for k in headers):
            token = os.environ.get("RESEARCH_WORKER_GATEWAY_AUTH_TOKEN") or SERVICE_TOKEN
            headers["Authorization"] = f"Bearer {token}"
        return original(self, method, url, headers=headers, **kwargs)

    monkeypatch.setattr(TestClient, "request", _request)
    yield
