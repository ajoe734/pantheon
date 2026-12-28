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
import re
from typing import Any, Callable, Mapping

from integrations.openclaw.persona_agent_sync import GOVERNED_MCP_SERVERS, MCP_BROKER_REFS

GOVERNED = {server_id: spec["entry"] for server_id, spec in GOVERNED_MCP_SERVERS.items()}
SECRET_KEY = re.compile(r"(token|secret|password|credential|authorization|api[_-]?key)", re.I)
ALLOWED_ENV_PREFIXES = ("PERSONA_",)
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


def _http_error_detail(exc: Exception) -> str:
    parts = [type(exc).__name__]
    code = getattr(exc, "code", None)
    if isinstance(code, int):
        parts.append(str(code))
    reader = getattr(exc, "read", None)
    if callable(reader):
        try:
            raw = reader(4096)
            payload = json.loads(raw.decode("utf-8", errors="replace")) if isinstance(raw, (bytes, bytearray)) else None
        except Exception:
            payload = None
        if isinstance(payload, Mapping):
            for field in ("error_code", "reason"):
                value = payload.get(field)
                if isinstance(value, str) and _SAFE_TOKEN_RE.match(value):
                    parts.append(value)
    return ":".join(parts)


def entry_failures(server_id: str, entry: Any) -> list[str]:
    out: list[str] = []
    if not isinstance(entry, Mapping):
        return [f"{server_id}:registration_not_object"]
    if entry.get("command") != "node":
        out.append(f"{server_id}:command_not_node")
    args = entry.get("args")
    expected_mode = str(GOVERNED_MCP_SERVERS[server_id].get("mode") or "--stdio")
    if (not isinstance(args, list) or len(args) != 2 or args[1] != expected_mode
            or not str(args[0]).endswith("/" + GOVERNED[server_id])):
        out.append(f"{server_id}:args_not_governed_stdio_entrypoint")
    if "env" in entry and entry["env"] is not None and not isinstance(entry["env"], Mapping):
        out.append(f"{server_id}:env_not_object")
    else:
        env = entry.get("env") if isinstance(entry.get("env"), Mapping) else {}
        for key, value in env.items():
            key_str = str(key)
            if key_str in MCP_BROKER_REFS:
                if value != MCP_BROKER_REFS[key_str]:
                    out.append(f"{server_id}:env_key_not_activation_flag:{key}")
                continue
            if SECRET_KEY.search(key_str) or not key_str.startswith(ALLOWED_ENV_PREFIXES) or str(value) != "true":
                out.append(f"{server_id}:env_key_not_activation_flag:{key}")
    extra = set(entry) - {"command", "args", "env"}
    if extra:
        out.append(f"{server_id}:unexpected_keys:{','.join(sorted(extra))}")
    return out


def verify_mcp_registration(adapter_get: Callable[[str], dict[str, Any]]) -> dict[str, Any]:
    failures: list[str] = []
    report: dict[str, Any] = {"probe": "persona-tool-mcp-registration-readback", "passed": False,
                              "desired_active": None, "registered": None, "failures": failures}
    try:
        body = adapter_get("/api/openclaw-adapter/agents/mcp/governed-servers")
    except Exception as exc:
        failures.append(f"gateway_registration_read_failed:{_http_error_detail(exc)}")
        return report
    desired = body.get("desired_active") if isinstance(body.get("desired_active"), Mapping) else None
    registered = body.get("registered") if isinstance(body.get("registered"), Mapping) else None
    report["desired_active"], report["registered"] = desired, registered
    if desired is None or registered is None or set(desired) != set(GOVERNED):
        failures.append("registration_readback_malformed")
        return report
    if not any(desired.values()) and not registered:
        report.update({"not_applicable": True, "reason": "no_mcp_server_activated"})
        return report
    for server_id in GOVERNED:
        want, have = bool(desired.get(server_id)), server_id in registered
        if want and not have:
            failures.append(f"{server_id}:active_but_not_registered_with_gateway")
        elif have and not want:
            failures.append(f"{server_id}:registered_but_not_owner_active")
        elif have:
            failures.extend(entry_failures(server_id, registered[server_id]))
    violations = body.get("deny_all_violations")
    if not isinstance(violations, list):
        failures.append("deny_all_check_missing")
    elif violations:
        failures.append(f"deny_all_agent_policy_violation:{','.join(str(v) for v in violations)[:200]}")
    report["passed"] = not failures
    return report
