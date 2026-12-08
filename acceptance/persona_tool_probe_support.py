"""Shared read-only transport and hosted-internal env resolution for the Persona tool acceptance probes.

PERSONA-TOOL-R1-MCP-RUNTIME-AND-PROBES-20261208 AC3. These probes run inside a compose container
(``# acceptance-compose-service: persona``), so the Persona owner, Governance and Gateway adapter
are reached by their compose URLs with the container's own service principals. Nothing here
mutates: every call is an HTTP GET with a bounded body. When a required input is genuinely absent
the probe exits 77 (skip) naming the input; it never passes on missing evidence.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.request import Request, urlopen

SKIP_EXIT = 77
MAX_BODY = 1024 * 1024
# Hosted dev ordinary trading personas (PERSONA-TOOL-R1-P0C-P1B-LIVE-ACTIVATION-20261208 cohort).
DEFAULT_PERSONA_IDS = (
    "persona-2448c7053e33ea48da47",
    "persona-ee7112a829d38b9135ac",
    "persona-6507750312870d03a241",
)
GovGet = Callable[[str], dict[str, Any]]


def http_get_json(url: str, headers: Mapping[str, str], *, timeout: float = 10.0) -> dict[str, Any]:
    req = Request(url, headers={**dict(headers), "Accept": "application/json"}, method="GET")
    with urlopen(req, timeout=timeout) as resp:  # noqa: S310 - operator-configured service URL
        raw = resp.read(MAX_BODY + 1)
    if len(raw) > MAX_BODY:
        raise ValueError("response_budget_exceeded")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("response_not_object")
    return data


def _env_or_file(env: Mapping[str, str], *names: str) -> str:
    for name in names:
        value = str(env.get(name) or "").strip()
        if value:
            return value
        path = str(env.get(f"{name}_FILE") or "").strip()
        if path:
            try:
                value = Path(path).read_text(encoding="utf-8").strip()
            except OSError:
                value = ""
            if value:
                return value
    return ""


def resolve_probe_env(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Resolve probe inputs, preferring explicit PANTHEON_PROBE_* then the hosting container's own env."""
    env = os.environ if env is None else env
    persona_ids_raw = (str(env.get("PANTHEON_PROBE_PERSONA_ID") or "").strip()
                       or str(env.get("ACCEPTANCE_EXPECTED_PERSONA_IDS") or "").strip())
    persona_ids = [p.strip() for p in persona_ids_raw.split(",") if p.strip()] or list(DEFAULT_PERSONA_IDS)
    resolved: dict[str, Any] = {
        "persona_url": (str(env.get("PANTHEON_PERSONA_API_URL") or "").strip() or "http://persona:8002").rstrip("/"),
        "persona_token": _env_or_file(env, "PANTHEON_PERSONA_READ_TOKEN", "PANTHEON_PERSONA_SERVICE_TOKEN",
                                      "PERSONA_SERVICE_TOKEN"),
        "gov_url": (str(env.get("PANTHEON_GOVERNANCE_API_URL") or "").strip() or "http://governance:8082").rstrip("/"),
        "gov_token": _env_or_file(env, "PANTHEON_GOVERNANCE_READ_TOKEN", "PERSONA_GOVERNANCE_SERVICE_TOKEN"),
        "adapter_url": (str(env.get("PANTHEON_OPENCLAW_GATEWAY_ADAPTER_URL") or "").strip()).rstrip("/"),
        "adapter_token": _env_or_file(env, "PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN"),
        "tenant_id": (str(env.get("PANTHEON_PROBE_TENANT_ID") or "").strip()
                      or str(env.get("PERSONA_DEFAULT_TENANT_ID") or "").strip()
                      or str(env.get("PANTHEON_TENANT_ID") or "").strip()),
        "persona_ids": persona_ids,
        "request_id": str(env.get("PANTHEON_PROBE_REQUEST_ID") or "").strip() or None,
        "decision_id": str(env.get("PANTHEON_PROBE_DECISION_ID") or "").strip() or None,
    }
    required = {"persona_token": "PANTHEON_PERSONA_READ_TOKEN", "gov_token": "PANTHEON_GOVERNANCE_READ_TOKEN",
                "tenant_id": "PANTHEON_PROBE_TENANT_ID"}
    resolved["missing"] = [label for key, label in required.items() if not resolved[key]]
    return resolved


def persona_getter(cfg: Mapping[str, Any]) -> GovGet:
    headers = {"Authorization": f"Bearer {cfg['persona_token']}", "X-Tenant-Id": cfg["tenant_id"]}
    return lambda path: http_get_json(cfg["persona_url"] + path, headers)


def governance_getter(cfg: Mapping[str, Any]) -> GovGet:
    headers = {"Authorization": f"Bearer {cfg['gov_token']}", "X-Tenant-Id": cfg["tenant_id"]}
    return lambda path: http_get_json(cfg["gov_url"] + path, headers)


def adapter_getter(cfg: Mapping[str, Any]) -> GovGet | None:
    if not cfg.get("adapter_url"):
        return None
    headers = {"Authorization": f"Bearer {cfg['adapter_token']}"} if cfg.get("adapter_token") else {}
    return lambda path: http_get_json(cfg["adapter_url"] + path, headers)


def skip_report(probe: str, missing: list[str]) -> dict[str, Any]:
    return {"probe": probe, "status": "skipped", "reason": "probe_env_incomplete", "missing_env": missing}


def run_per_persona(
    probe: str,
    cfg: Mapping[str, Any],
    verify: Callable[[str], dict[str, Any]],
) -> tuple[int, dict[str, Any]]:
    """Run ``verify(persona_id)`` for each configured persona; any failure fails the probe.

    A persona with nothing to verify (``not_applicable``) is skipped; if EVERY persona is not
    applicable the probe is a skip (77), never a pass.
    """
    reports = [verify(persona_id) for persona_id in cfg["persona_ids"]]
    applicable = [r for r in reports if not r.get("not_applicable")]
    out: dict[str, Any] = {"probe": probe, "reports": reports}
    if not applicable:
        out.update({"status": "skipped", "reason": "no_applicable_persona_evidence"})
        return SKIP_EXIT, out
    passed = all(r.get("passed") is True for r in applicable)
    out["passed"] = passed
    return (0 if passed else 1), out
