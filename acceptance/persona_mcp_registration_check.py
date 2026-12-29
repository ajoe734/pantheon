"""DEV-B live OpenClaw MCP registration vs owner activation parity (PERSONA-TOOL-R1-MCP-RUNTIME-AND-PROBES-20261208 AC3).

The earlier DEV-B probe compared a file with itself and passed with an empty environment. This one
reads the LIVE Gateway ``mcp.servers`` registration (through the adapter readback) and compares it with
the owner's activation policy:
  * an owner-active server must be registered with the exact governed command and no credential;
  * an inactive server must NOT be registered (a stray registration fails);
  * a deny-all agent that allows anything fails;
  * when no server is activated at all there is nothing to verify: ``not_applicable`` (a skip, never a pass).
"""
from __future__ import annotations

import json
from typing import Any, Callable, Mapping
from urllib.error import HTTPError

from integrations.openclaw.persona_agent_sync import (
    GOVERNED_MCP_BROKER_REF_FIELDS,
    GOVERNED_MCP_BROKER_REF_STATES,
    GOVERNED_MCP_SERVERS,
    GOVERNED_MCP_SHAPES,
    governed_mcp_broker_ref_issues,
    governed_mcp_shape_mismatches,
)

_BROKER_REF_FIELD_CODES = frozenset(field for field, _ in GOVERNED_MCP_BROKER_REF_FIELDS)


def _format_broker_ref_issues(raw: Any) -> str:
    if not isinstance(raw, Mapping) or not raw:
        return ""
    for key, value in raw.items():
        if (not isinstance(key, str) or key not in _BROKER_REF_FIELD_CODES
                or not isinstance(value, str) or value not in GOVERNED_MCP_BROKER_REF_STATES):
            return ""
    return ",".join(
        f"{field}={raw[field]}"
        for field, _ in GOVERNED_MCP_BROKER_REF_FIELDS
        if field in raw
    )

# Treat even the authenticated adapter response as untrusted diagnostic input.
_READBACK_REASONS = frozenset({
    "gateway_mcp_raw_config_unavailable",
    "gateway_mcp_servers_not_object",
    "ambiguous_governed_mcp_prefix",
    "invalid_governed_mcp_server",
    "untrusted_persona_mcp_plugin_dist",
    "agents_list_unreadable",
    "readback_unavailable",
})


def _http_error_detail(exc: HTTPError) -> str:
    if exc.code != 503:
        return {401: "HTTPError:401", 403: "HTTPError:403"}.get(exc.code, "HTTPError")
    detail = "HTTPError:503"
    try:
        raw = exc.read(4097)
        payload = json.loads(raw) if len(raw) <= 4096 else None
    except Exception:
        return detail
    if not isinstance(payload, dict):
        return detail
    code = payload.get("error_code")
    if code == "AGENT_SERVICE_AUTH_MISCONFIGURED":
        return detail + ":AGENT_SERVICE_AUTH_MISCONFIGURED"
    if code != "GOVERNED_MCP_READBACK_FAILED":
        return detail
    detail += ":GOVERNED_MCP_READBACK_FAILED"
    reason = payload.get("reason")
    if isinstance(reason, str) and reason in _READBACK_REASONS:
        detail += ":" + reason
    if reason == "invalid_governed_mcp_server":
        server_id, shape = payload.get("server_id"), payload.get("shape")
        if (isinstance(server_id, str) and server_id in GOVERNED_MCP_SERVERS
                and isinstance(shape, str) and shape in GOVERNED_MCP_SHAPES):
            detail += f":{server_id}:{shape}"
            if shape == "broker_refs":
                ref_detail = _format_broker_ref_issues(payload.get("broker_ref_issues"))
                if ref_detail:
                    detail += f":{ref_detail}"
    return detail


def entry_failures(server_id: str, entry: Any) -> list[str]:
    if server_id not in GOVERNED_MCP_SERVERS:
        return ["unknown_governed_server"]
    if not isinstance(entry, Mapping):
        return [f"{server_id}:registration_not_object"]
    mismatches = set(governed_mcp_shape_mismatches(server_id, entry))
    out = [f"{server_id}:{code}" for shape, code in (
        ("command", "command_not_node"),
        ("args", "args_not_governed_stdio_entrypoint"),
        ("entry_keys", "unexpected_keys"),
    ) if shape in mismatches]
    env = entry.get("env")
    if not isinstance(env, Mapping):
        return [*out, f"{server_id}:env_not_object"]
    # Registration proof is stricter than reconcile safety: references and activation are required.
    ref_issues = governed_mcp_broker_ref_issues(env, require_both=True)
    if ref_issues:
        ref_detail = _format_broker_ref_issues(ref_issues)
        out.append(f"{server_id}:invalid_broker_refs:{ref_detail}" if ref_detail else f"{server_id}:invalid_broker_refs")
    spec = GOVERNED_MCP_SERVERS[server_id]
    if (mismatches & {"env_keys", "env_flag_values"} or spec["owner_approval_env"] not in env
            or not set(env).intersection(spec["activation_envs"])):
        out.append(f"{server_id}:invalid_activation_flags")
    return out


def verify_mcp_registration(adapter_get: Callable[[str], dict[str, Any]]) -> dict[str, Any]:
    failures: list[str] = []
    report: dict[str, Any] = {"probe": "persona-tool-mcp-registration-readback", "passed": False,
                              "desired_active": None, "registered": None, "failures": failures}
    try:
        body = adapter_get("/api/openclaw-adapter/agents/mcp/governed-servers")
    except HTTPError as exc:
        failures.append(f"gateway_registration_read_failed:{_http_error_detail(exc)}")
        return report
    except Exception:
        failures.append("gateway_registration_read_failed")
        return report
    desired = body.get("desired_active") if isinstance(body, Mapping) else None
    registered = body.get("registered") if isinstance(body, Mapping) else None
    if (not isinstance(desired, Mapping) or set(desired) != set(GOVERNED_MCP_SERVERS)
            or not all(isinstance(value, bool) for value in desired.values())
            or not isinstance(registered, Mapping) or set(registered) - GOVERNED_MCP_SERVERS.keys()):
        failures.append("registration_readback_malformed")
        return report
    # Never serialize config, unexpected keys, agent IDs or upstream exception text.
    report["desired_active"] = dict(desired)
    report["registered"] = sorted(registered)
    violations = body.get("deny_all_violations")
    if not isinstance(violations, list):
        failures.append("deny_all_check_missing")
    elif violations:
        failures.append("deny_all_agent_policy_violation")
    if not failures and not any(desired.values()) and not registered:
        report.update({"not_applicable": True, "reason": "no_mcp_server_activated"})
        return report
    for server_id in GOVERNED_MCP_SERVERS:
        want, have = desired[server_id], server_id in registered
        if want and not have:
            failures.append(f"{server_id}:active_but_not_registered_with_gateway")
        elif have and not want:
            failures.append(f"{server_id}:registered_but_not_owner_active")
        elif have:
            failures.extend(entry_failures(server_id, registered[server_id]))
    report["passed"] = not failures
    return report
