"""Contract for the projector service JWT helper kept in run_isolated_l12_runtime_e2e."""

from __future__ import annotations

import base64
import json

from scripts import run_isolated_l12_runtime_e2e as harness


def test_mint_projector_service_jwt_has_required_role_and_claims() -> None:
    secret = "test-isolated-secret-48"
    token = harness._mint_projector_service_jwt(
        secret,
        tenant_id="tenant-isolated",
        issuer="pantheon-l12-isolated-e2e",
        audience="pantheon-operator-bff",
    )
    import base64
    payload_b64 = token.split(".")[1]
    payload_b64 += "=" * ((4 - len(payload_b64) % 4) % 4)
    claims = json.loads(base64.urlsafe_b64decode(payload_b64))
    assert claims["roles"] == ["source_ingest_reader"]
    assert claims["tenant_id"] == "tenant-isolated"
    assert claims["iss"] == "pantheon-l12-isolated-e2e"
    assert claims["aud"] == "pantheon-operator-bff"
    assert claims["sub"] == "agora-market-projector"
