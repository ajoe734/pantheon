"""Projector service JWT minting helper.

The isolated L1-L12 provider qualification harness that used to live here was
removed with its nonprod-deploy.yml job (no run since 2026-12-01 ever used it).
Only the JWT helper stays, because
``scripts/test_project_market_data_to_bff_agora_surfaces.py`` still mints its
source-ingest reader tokens with it.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any, Mapping


def _mint_projector_service_jwt(
    secret: str,
    *,
    tenant_id: str,
    issuer: str | None = None,
    audience: str | None = None,
    subject: str = "agora-market-projector",
    roles: tuple[str, ...] = ("source_ingest_reader",),
    ttl_seconds: int | None = None,
    extra_claims: Mapping[str, Any] | None = None,
) -> str:
    header = {"alg": "HS256", "typ": "JWT"}
    claims: dict[str, Any] = {"sub": subject, "roles": list(roles), "tenant_id": tenant_id}
    claims.update(extra_claims or {})
    if issuer:
        claims["iss"] = issuer
    if audience:
        claims["aud"] = audience
    if ttl_seconds is not None:
        claims["exp"] = int(time.time()) + ttl_seconds
    b64 = lambda d: base64.urlsafe_b64encode(d).rstrip(b"=").decode("ascii")
    h = b64(json.dumps(header, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    c = b64(json.dumps(claims, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    sig = hmac.new(secret.encode("utf-8"), f"{h}.{c}".encode("ascii"), hashlib.sha256).digest()
    return f"{h}.{c}.{b64(sig)}"
