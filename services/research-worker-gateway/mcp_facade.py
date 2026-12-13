"""Same-owner thin MCP JSON-RPC 2.0 facade for Research Worker Gateway.

Architectural invariants (PR #8268 v2 / PERSONA-TOOL-P2-B-20261201):
- Owned by and mounted directly inside ``services/research-worker-gateway``.
- Zero second job store, zero second worker registry, zero generic Python sandbox.
- Only exposes activated, non-deferred, non-stub research workers when runtime
  isolation and real-backend gates are satisfied (priority: ``statsmodels``).
- Rejects deferred OSS workers (``qlib``, ``vectorbt``, ``quantlib``, ``finrl``,
  ``rllib``, ``ray_tune``, ``trl``, ``wandb``, ``openclaw``) with ``activation_deferred``.
- Rejects stub/fixture/manual worker identities with ``stub_worker_forbidden``.
- Rejects shell/secret/admin/order/trade/capital/RuntimeBinding capabilities.
- Rejects model-supplied forged identity/auth/sandbox-bypass parameters; tenant,
  persona, run, session, and Governance decision come strictly from host context.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

MCP_SERVER_ID = "pantheon-research-worker-gateway-mcp"
MCP_SERVER_VERSION = "1.0.0"
MCP_PROTOCOL_VERSION = "2025-03-26"

TOOL_QUANT_DIAGNOSTICS = "quant_research_run_diagnostics"
TOOL_QUANT_DIAGNOSTICS_ALIAS = "quant_research.run_diagnostics"
TOOL_QUANT_DIAGNOSTICS_VERSION = "1.0.0"

QUANT_DIAGNOSTICS_TOOL_ALIASES: Dict[str, str] = {
    TOOL_QUANT_DIAGNOSTICS_ALIAS: TOOL_QUANT_DIAGNOSTICS,
}

STATSMODELS_ACTIVATION_EVIDENCE_REF = "support/evidence/RES-ACT-STAT-001-V2/closeout.md"
STATSMODELS_ACTIVATION_CRITERIA_REF = "services/research/statsmodels/ACTIVATION_CRITERIA.md"
SUPPORTED_ANALYSIS_PATHS = ("cointegration", "var_vecm", "markov_switching")

MAX_PRICE_SERIES = 20
MAX_FACTOR_SERIES = 10
MIN_OBSERVATIONS = 10
MAX_OBSERVATIONS = 2000
# markov_switching: the model needs >=100 obs and its per-session output must stay under the 256 KiB worker output cap.
MARKOV_MIN_OBSERVATIONS = 100
MARKOV_MAX_OBSERVATIONS = 250

DEFERRED_WORKER_TOOL_MAP: Dict[str, str] = {
    "qlib": "qlib",
    "quant_research_run_alpha": "qlib",
    "quant_research.run_alpha": "qlib",
    "mcp-tool-rwg-qlib": "qlib",
    "vectorbt": "vectorbt",
    "backtest_run": "vectorbt",
    "backtest.run": "vectorbt",
    "mcp-tool-rwg-vectorbt": "vectorbt",
    "quantlib": "quantlib",
    "pricing_run_analytics": "quantlib",
    "pricing.run_analytics": "quantlib",
    "mcp-tool-rwg-quantlib": "quantlib",
    "finrl": "finrl",
    "ml_train_policy": "finrl",
    "ml.train_policy": "finrl",
    "mcp-tool-rwg-finrl": "finrl",
    "rllib": "rllib",
    "ml_run_rl_experiment": "rllib",
    "ml.run_rl_experiment": "rllib",
    "ray_tune": "ray_tune",
    "ml_tune": "ray_tune",
    "ml.tune": "ray_tune",
    "trl": "trl",
    "wandb": "wandb",
    "openclaw": "openclaw",
}

STUB_WORKER_IDENTITIES = frozenset({
    "stub",
    "handoff_only",
    "manual",
    "stub_statsmodels",
    "stub_quantlib",
    "stub_vectorbt",
    "stub_qlib",
    "fixture",
    "smoke",
})

FORBIDDEN_CAPABILITY_MARKERS = (
    "shell",
    "exec",
    "bash",
    "secret",
    "token",
    "credential",
    "admin",
    "order",
    "trade",
    "trading",
    "broker",
    "capital",
    "runtime_binding",
    "runtimebinding",
    "lifecycle_promote",
    "deploy",
    "live_execute",
    "lean",
    "signalstore",
    "signal_store",
    "registry_write",
    "governance_write",
)

FORBIDDEN_PARAM_KEYS = frozenset({
    "tenant_id",
    "persona_id",
    "actor_id",
    "actor_roles",
    "session_key",
    "run_id",
    "run_ref",
    "approval_id",
    "governance_decision_id",
    "entitled_scopes",
    "data_classes",
    "owner_approved",
    "server_url",
    "endpoint",
    "url",
    "credential",
    "token",
    "secret",
    "profile_revision",
    "backend",
    "allow_stub",
    "bypass_sandbox",
    "network_access",
    "dataset_path",
    "entrypoint",
    "command",
})

# Exact JSON Schema mirrored in services/openclaw-gateway-adapter/persona_tool_broker.py.
QUANT_DIAGNOSTICS_PARAMETERS_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["purpose", "source_dataset_ref", "price_series", "factor_series"],
    "properties": {
        "worker": {
            "type": "string",
            "enum": ["statsmodels"],
            "description": "Activated research worker family (statsmodels only; deferred and stub workers are rejected).",
        },
        "analysis_paths": {
            "type": "array",
            "minItems": 1,
            "maxItems": 3,
            "items": {
                "type": "string",
                "enum": ["cointegration", "var_vecm", "markov_switching"],
            },
            "description": "Econometric diagnostics to run (default: ['cointegration', 'var_vecm']).",
        },
        "source_dataset_ref": {
            "type": "string",
            "minLength": 3,
            "maxLength": 160,
            "description": "Governed dataset or P2-A snapshot reference (e.g. daily_bars:gmd-... or dataset:...).",
        },
        "dataset_manifest_digest": {
            "type": "string",
            "minLength": 8,
            "maxLength": 128,
            "description": "Optional immutable manifest digest from the governed dataset owner.",
        },
        "snapshot_id": {
            "type": "string",
            "minLength": 4,
            "maxLength": 120,
            "description": "Optional P2-A governed snapshot_id.",
        },
        "as_of": {
            "type": "string",
            "minLength": 10,
            "maxLength": 64,
            "description": "Optional point-in-time UTC ISO-8601 timestamp.",
        },
        "price_series": {
            "type": "object",
            "minProperties": 2,
            "maxProperties": MAX_PRICE_SERIES,
            "additionalProperties": {
                "type": "array",
                "minItems": MIN_OBSERVATIONS,
                "maxItems": MAX_OBSERVATIONS,
                "items": {"type": "number"},
            },
            "description": "At least 2 equal-length finite numeric price series from the governed dataset.",
        },
        "factor_series": {
            "type": "object",
            "minProperties": 1,
            "maxProperties": MAX_FACTOR_SERIES,
            "additionalProperties": {
                "type": "array",
                "minItems": MIN_OBSERVATIONS,
                "maxItems": MAX_OBSERVATIONS,
                "items": {"type": "number"},
            },
            "description": "At least 1 equal-length finite numeric factor/return series from the governed dataset.",
        },
        "seed": {
            "type": "integer",
            "minimum": 0,
            "maximum": 2147483647,
            "description": "Deterministic random seed for reproducible reruns (default 0).",
        },
        "purpose": {
            "type": "string",
            "minLength": 1,
            "maxLength": 200,
            "description": "Research hypothesis or diagnostic purpose.",
        },
        "idempotency_key": {
            "type": "string",
            "minLength": 1,
            "maxLength": 120,
            "description": "Optional tenant-scoped idempotency key for deterministic replay.",
        },
    },
}


def compute_schema_digest(schema: Mapping[str, Any]) -> str:
    canonical = json.dumps(schema, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


QUANT_DIAGNOSTICS_SCHEMA_DIGEST = compute_schema_digest(QUANT_DIAGNOSTICS_PARAMETERS_SCHEMA)


@dataclass(frozen=True)
class HostInvocationContext:
    tenant_id: str
    persona_id: str
    run_ref: str
    session_key: str = ""
    governance_decision_id: str = ""
    trace_id: str = ""
    actor_id: str = ""


class McpFacadeRefusal(Exception):
    """Domain refusal projected cleanly into MCP tool error or HTTP error."""

    def __init__(
        self,
        status_code: int,
        reason: str,
        message: str,
        *,
        extra: Optional[Mapping[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.reason = reason
        self.message = message
        self.extra = dict(extra) if extra else {}


def is_forbidden_capability_name(name: str) -> bool:
    lower = str(name or "").strip().lower()
    if not lower:
        return True
    return any(marker in lower for marker in FORBIDDEN_CAPABILITY_MARKERS)


def normalize_tool_name(name: str) -> str:
    clean = str(name or "").strip()
    return QUANT_DIAGNOSTICS_TOOL_ALIASES.get(clean, clean)


def find_forbidden_param_key(arguments: Mapping[str, Any]) -> Optional[str]:
    for key in arguments.keys():
        clean = str(key).strip().lower()
        if clean in FORBIDDEN_PARAM_KEYS:
            return clean
    return None


def validate_diagnostics_arguments(arguments: Mapping[str, Any]) -> Dict[str, Any]:
    """Validate and normalize model arguments for ``quant_research_run_diagnostics``."""
    if not isinstance(arguments, Mapping):
        raise McpFacadeRefusal(422, "invalid_parameters", "tool arguments must be a JSON object")

    forged = find_forbidden_param_key(arguments)
    if forged is not None:
        raise McpFacadeRefusal(
            403,
            "forged_identity_parameter",
            f"model parameters must not supply host-bound or sandbox-bypass field: {forged}",
        )

    allowed_keys = set(QUANT_DIAGNOSTICS_PARAMETERS_SCHEMA["properties"].keys())
    unknown_keys = sorted(set(str(k) for k in arguments.keys()) - allowed_keys)
    if unknown_keys:
        raise McpFacadeRefusal(
            422,
            "invalid_parameters",
            f"unexpected parameter(s): {', '.join(unknown_keys)}",
        )

    raw_worker = arguments.get("worker", "statsmodels")
    if not isinstance(raw_worker, str) or not raw_worker.strip():
        raise McpFacadeRefusal(422, "invalid_parameters", "worker must be a non-empty string")
    worker = raw_worker.strip().lower()
    if worker in STUB_WORKER_IDENTITIES:
        raise McpFacadeRefusal(
            403,
            "stub_worker_forbidden",
            f"worker '{worker}' is a stub/fixture/manual identity and cannot be invoked as a research tool",
        )
    if worker in DEFERRED_WORKER_TOOL_MAP:
        deferred_id = DEFERRED_WORKER_TOOL_MAP[worker]
        raise McpFacadeRefusal(
            403,
            "activation_deferred",
            f"worker '{deferred_id}' is deferred in Research Worker Gateway and not activated for MCP invocation",
            extra={"worker": deferred_id, "recommended_capability_gap_type": "worker_activation"},
        )
    if worker != "statsmodels":
        raise McpFacadeRefusal(422, "unknown_worker", f"unsupported worker '{worker}'")

    purpose = arguments.get("purpose")
    if not isinstance(purpose, str) or not purpose.strip() or len(purpose) > 200:
        raise McpFacadeRefusal(422, "invalid_parameters", "purpose must be a non-empty string (<=200 chars)")

    source_dataset_ref = arguments.get("source_dataset_ref")
    if (
        not isinstance(source_dataset_ref, str)
        or len(source_dataset_ref.strip()) < 3
        or len(source_dataset_ref.strip()) > 160
    ):
        raise McpFacadeRefusal(
            422,
            "invalid_parameters",
            "source_dataset_ref must be a governed dataset reference (3..160 chars)",
        )
    if source_dataset_ref.strip().startswith(("/", "~", "file://", "http://", "https://")):
        raise McpFacadeRefusal(
            403,
            "forged_identity_parameter",
            "source_dataset_ref must be a canonical dataset/snapshot ref, never a local path or external URL",
        )

    raw_paths = arguments.get("analysis_paths", ["cointegration", "var_vecm"])
    if not isinstance(raw_paths, list) or not raw_paths or len(raw_paths) > 3:
        raise McpFacadeRefusal(422, "invalid_parameters", "analysis_paths must be a list of 1..3 supported paths")
    analysis_paths: list[str] = []
    for item in raw_paths:
        if not isinstance(item, str) or item.strip() not in SUPPORTED_ANALYSIS_PATHS:
            raise McpFacadeRefusal(
                422,
                "invalid_parameters",
                f"unsupported analysis_path {item!r}; allowed={list(SUPPORTED_ANALYSIS_PATHS)}",
            )
        clean_path = item.strip()
        if clean_path not in analysis_paths:
            analysis_paths.append(clean_path)

    def _validate_series_map(raw: Any, *, field_name: str, min_series: int, max_series: int) -> Dict[str, List[float]]:
        if not isinstance(raw, Mapping):
            raise McpFacadeRefusal(422, "invalid_parameters", f"{field_name} must be a mapping of series_name -> numbers")
        if len(raw) < min_series or len(raw) > max_series:
            raise McpFacadeRefusal(
                422,
                "invalid_parameters",
                f"{field_name} must contain {min_series}..{max_series} series; got {len(raw)}",
            )
        cleaned: Dict[str, List[float]] = {}
        for name, values in raw.items():
            if not isinstance(name, str) or not name.strip() or len(name) > 64:
                raise McpFacadeRefusal(422, "invalid_parameters", f"invalid series name in {field_name}")
            if not isinstance(values, list) or len(values) < MIN_OBSERVATIONS or len(values) > MAX_OBSERVATIONS:
                raise McpFacadeRefusal(
                    422,
                    "invalid_parameters",
                    f"{field_name}.{name} must contain {MIN_OBSERVATIONS}..{MAX_OBSERVATIONS} finite numbers",
                )
            nums: List[float] = []
            for idx, v in enumerate(values):
                if isinstance(v, bool) or not isinstance(v, (int, float)):
                    raise McpFacadeRefusal(
                        422,
                        "invalid_parameters",
                        f"{field_name}.{name}[{idx}] must be numeric",
                    )
                fv = float(v)
                if not math.isfinite(fv):
                    raise McpFacadeRefusal(
                        422,
                        "invalid_parameters",
                        f"{field_name}.{name}[{idx}] must be finite",
                    )
                nums.append(fv)
            cleaned[name.strip()] = nums
        return cleaned

    price_series = _validate_series_map(
        arguments.get("price_series"),
        field_name="price_series",
        min_series=2,
        max_series=MAX_PRICE_SERIES,
    )
    factor_series = _validate_series_map(
        arguments.get("factor_series"),
        field_name="factor_series",
        min_series=1,
        max_series=MAX_FACTOR_SERIES,
    )
    lengths = {len(vals) for vals in (*price_series.values(), *factor_series.values())}
    if len(lengths) != 1:
        raise McpFacadeRefusal(422, "invalid_parameters", "all price_series and factor_series must have equal length")

    if "markov_switching" in analysis_paths:
        n_obs = next(iter(lengths))
        if n_obs < MARKOV_MIN_OBSERVATIONS or n_obs > MARKOV_MAX_OBSERVATIONS:
            raise McpFacadeRefusal(
                422,
                "invalid_parameters",
                f"markov_switching requires {MARKOV_MIN_OBSERVATIONS}..{MARKOV_MAX_OBSERVATIONS} observations; got {n_obs}",
            )

    raw_seed = arguments.get("seed", 0)
    if isinstance(raw_seed, bool) or not isinstance(raw_seed, int) or raw_seed < 0 or raw_seed > 2_147_483_647:
        raise McpFacadeRefusal(422, "invalid_parameters", "seed must be an integer between 0 and 2147483647")

    optional_strings: Dict[str, Optional[str]] = {}
    for opt_name, min_len, max_len in (
        ("dataset_manifest_digest", 8, 128),
        ("snapshot_id", 4, 120),
        ("as_of", 10, 64),
        ("idempotency_key", 1, 120),
    ):
        val = arguments.get(opt_name)
        if val is None:
            optional_strings[opt_name] = None
            continue
        if not isinstance(val, str) or len(val.strip()) < min_len or len(val.strip()) > max_len:
            raise McpFacadeRefusal(
                422,
                "invalid_parameters",
                f"{opt_name} must be a string ({min_len}..{max_len} chars)",
            )
        optional_strings[opt_name] = val.strip()

    return {
        "worker": "statsmodels",
        "analysis_paths": analysis_paths,
        "source_dataset_ref": source_dataset_ref.strip(),
        "dataset_manifest_digest": optional_strings["dataset_manifest_digest"],
        "snapshot_id": optional_strings["snapshot_id"],
        "as_of": optional_strings["as_of"],
        "price_series": price_series,
        "factor_series": factor_series,
        "seed": raw_seed,
        "purpose": purpose.strip(),
        "idempotency_key": optional_strings["idempotency_key"],
    }


class ResearchWorkerMcpFacade:
    """Thin MCP JSON-RPC 2.0 facade backed strictly by the Research Worker Gateway owner."""

    def __init__(
        self,
        *,
        readiness_fn: Callable[[], Dict[str, Any]],
        worker_registry_fn: Callable[[], Mapping[str, Mapping[str, Any]]],
        execute_diagnostics_fn: Callable[[Dict[str, Any], HostInvocationContext], Dict[str, Any]],
    ) -> None:
        self._readiness_fn = readiness_fn
        self._worker_registry_fn = worker_registry_fn
        self._execute_diagnostics_fn = execute_diagnostics_fn

    def _statsmodels_tool_descriptor(self, readiness: Mapping[str, Any]) -> Dict[str, Any]:
        invocable = bool(readiness.get("statsmodels_invocable"))
        return {
            "name": TOOL_QUANT_DIAGNOSTICS,
            "title": "Run Isolated Statsmodels Research Diagnostics",
            "description": (
                "Run reproducible econometric diagnostics (Engle-Granger cointegration, VAR/VECM, "
                "or filtered-only Markov-switching regime inference) in the existing isolated "
                "statsmodels Research Worker Gateway worker with bounded CPU/memory/time/output, "
                "read-only governed inputs, default-denied outbound network, and owner GET readback."
            ),
            "inputSchema": QUANT_DIAGNOSTICS_PARAMETERS_SCHEMA,
            "annotations": {
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            "_meta": {
                "canonical_alias": TOOL_QUANT_DIAGNOSTICS_ALIAS,
                "server_id": MCP_SERVER_ID,
                "server_version": MCP_SERVER_VERSION,
                "tool_version": TOOL_QUANT_DIAGNOSTICS_VERSION,
                "schema_digest": QUANT_DIAGNOSTICS_SCHEMA_DIGEST,
                "underlying_oss": "statsmodels",
                "worker_id": "statsmodels",
                "adapter_ref": "services/research/statsmodels/worker.py",
                "activation_state": "activated_isolated_read_only" if invocable else str(readiness.get("reason") or "deferred"),
                "activation_evidence_ref": STATSMODELS_ACTIVATION_EVIDENCE_REF,
                "activation_criteria_ref": STATSMODELS_ACTIVATION_CRITERIA_REF,
                "effect_class": "read_only_research_compute",
                "data_scope": "governed_research_diagnostics",
                "network_sandbox_class": "default_denied_netns_rlimit",
                "production_activation": "disabled",
                "invocable": invocable,
                "readback_path_template": "/api/research-worker-gateway/jobs/{job_id}",
            },
        }

    def _classify_tool_target(self, raw_name: str) -> str:
        name = normalize_tool_name(raw_name)
        lower = name.lower()
        if is_forbidden_capability_name(lower):
            raise McpFacadeRefusal(
                403,
                "forbidden_capability",
                f"capability '{raw_name}' is outside the Persona research callable surface",
            )
        if lower in STUB_WORKER_IDENTITIES or any(
            lower.endswith(f"_{s}") or lower.endswith(f".{s}") for s in ("stub", "handoff_only", "manual")
        ):
            raise McpFacadeRefusal(
                403,
                "stub_worker_forbidden",
                f"stub/fixture/manual worker identity '{raw_name}' is never exposed for Persona MCP invocation",
            )
        if lower in DEFERRED_WORKER_TOOL_MAP:
            worker_id = DEFERRED_WORKER_TOOL_MAP[lower]
            reg = self._worker_registry_fn().get(worker_id) or {}
            raise McpFacadeRefusal(
                403,
                "activation_deferred",
                f"worker '{worker_id}' is deferred in Research Worker Gateway until its activation gate passes",
                extra={
                    "worker": worker_id,
                    "activation_gate": reg.get("activation_gate", "unknown"),
                    "recommended_capability_gap_type": "worker_activation",
                },
            )
        if name != TOOL_QUANT_DIAGNOSTICS:
            raise McpFacadeRefusal(
                404,
                "tool_not_discovered",
                f"tool '{raw_name}' is not registered on {MCP_SERVER_ID}",
            )
        return name

    def handle_jsonrpc(
        self,
        request_obj: Any,
        *,
        host_context: Optional[HostInvocationContext] = None,
    ) -> Optional[Dict[str, Any]]:
        if not isinstance(request_obj, Mapping):
            return self._jsonrpc_error(None, -32600, "Invalid Request: body must be a JSON object")

        jsonrpc = request_obj.get("jsonrpc")
        req_id = request_obj.get("id")
        method = request_obj.get("method")
        params = request_obj.get("params") if isinstance(request_obj.get("params"), Mapping) else {}

        if jsonrpc != "2.0" or not isinstance(method, str) or not method.strip():
            return self._jsonrpc_error(req_id, -32600, "Invalid Request: jsonrpc='2.0' and string method required")

        if method == "notifications/initialized":
            return None if req_id is None else self._jsonrpc_result(req_id, {"acknowledged": True})

        if method == "ping":
            return self._jsonrpc_result(req_id, {})

        readiness = self._readiness_fn()

        if method == "initialize":
            return self._jsonrpc_result(
                req_id,
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {
                        "name": MCP_SERVER_ID,
                        "version": MCP_SERVER_VERSION,
                    },
                    "_meta": {
                        "owner_service": "research-worker-gateway",
                        "production_activation": "disabled",
                        "isolation": readiness.get("isolation"),
                        "statsmodels_invocable": bool(readiness.get("statsmodels_invocable")),
                        "statsmodels_reason": readiness.get("reason"),
                        "stub_workers_exposed": False,
                    },
                },
            )

        if method == "tools/list":
            tools: List[Dict[str, Any]] = []
            if readiness.get("statsmodels_invocable"):
                tools.append(self._statsmodels_tool_descriptor(readiness))
            return self._jsonrpc_result(req_id, {"tools": tools})

        if method == "tools/describe":
            raw_name = str(params.get("name") or "").strip()
            try:
                self._classify_tool_target(raw_name)
            except McpFacadeRefusal as refusal:
                return self._jsonrpc_result(
                    req_id,
                    {
                        "isError": True,
                        "error": refusal.reason,
                        "message": refusal.message,
                        **refusal.extra,
                    },
                )
            return self._jsonrpc_result(
                req_id,
                {
                    "tool": self._statsmodels_tool_descriptor(readiness),
                    "isolation": readiness.get("isolation"),
                    "invocable": bool(readiness.get("statsmodels_invocable")),
                    "reason": readiness.get("reason"),
                },
            )

        if method == "tools/call":
            raw_name = str(params.get("name") or "").strip()
            arguments = params.get("arguments")
            if arguments is None:
                arguments = {}
            try:
                self._classify_tool_target(raw_name)
                if not isinstance(arguments, Mapping):
                    raise McpFacadeRefusal(422, "invalid_parameters", "arguments must be an object")
                forged = find_forbidden_param_key(arguments)
                if forged is not None:
                    raise McpFacadeRefusal(
                        403,
                        "forged_identity_parameter",
                        f"model parameters must not supply host-bound or sandbox-bypass field: {forged}",
                    )
                if not readiness.get("statsmodels_invocable"):
                    reason = str(readiness.get("reason") or "activation_deferred")
                    status = 503 if reason in {"research_worker_connector_disabled", "sandbox_isolation_unavailable"} else 403
                    raise McpFacadeRefusal(
                        status,
                        reason,
                        str(readiness.get("detail") or f"statsmodels MCP tool is unavailable: {reason}"),
                        extra={"isolation": readiness.get("isolation")},
                    )
                if (
                    host_context is None
                    or not str(host_context.tenant_id or "").strip()
                    or not str(host_context.persona_id or "").strip()
                    or not str(host_context.run_ref or "").strip()
                    or not str(host_context.governance_decision_id or "").strip()
                ):
                    raise McpFacadeRefusal(
                        403,
                        "host_context_required",
                        "verified host tenant_id, persona_id, run_ref, and governance_decision_id are required",
                    )
                validated = validate_diagnostics_arguments(arguments)
                result_payload = self._execute_diagnostics_fn(validated, host_context)
            except McpFacadeRefusal as refusal:
                err_payload = {
                    "error": "refused" if refusal.status_code < 500 else "unavailable",
                    "status_code": refusal.status_code,
                    "reason": refusal.reason,
                    "message": refusal.message,
                    **refusal.extra,
                }
                return self._jsonrpc_result(
                    req_id,
                    {
                        "isError": True,
                        "content": [{"type": "text", "text": json.dumps(err_payload, sort_keys=True)}],
                        "structuredContent": err_payload,
                    },
                )

            return self._jsonrpc_result(
                req_id,
                {
                    "isError": False,
                    "content": [{"type": "text", "text": json.dumps(result_payload, sort_keys=True)}],
                    "structuredContent": result_payload,
                },
            )

        return self._jsonrpc_error(req_id, -32601, f"Method not found: {method}")

    @staticmethod
    def _jsonrpc_result(req_id: Any, result: Dict[str, Any]) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    @staticmethod
    def _jsonrpc_error(req_id: Any, code: int, message: str) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def serve_stdio(
    facade: ResearchWorkerMcpFacade,
    *,
    host_context: Optional[HostInvocationContext] = None,
    stdin: Any = None,
    stdout: Any = None,
) -> int:
    """Run the same-owner MCP JSON-RPC 2.0 facade over newline-delimited stdio."""
    in_stream = stdin or sys.stdin
    out_stream = stdout or sys.stdout
    for raw_line in in_stream:
        line = raw_line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = ResearchWorkerMcpFacade._jsonrpc_error(None, -32700, f"Parse error: {exc}")
        else:
            resp = facade.handle_jsonrpc(payload, host_context=host_context)
        if resp is not None:
            out_stream.write(json.dumps(resp, ensure_ascii=False, separators=(",", ":")) + "\n")
            out_stream.flush()
    return 0


def probe_research_worker_mcp(
    base_url: str,
    *,
    auth_token: str = "",
    timeout_seconds: float = 10.0,
    expect_invocable: Optional[bool] = None,
) -> Dict[str, Any]:
    """Executable read-only acceptance probe for Research Worker Gateway MCP facade.

    Performs strictly read-only requests:
      1. GET /api/research-worker-gateway/capabilities
      2. POST /mcp initialize
      3. POST /mcp ping
      4. POST /mcp tools/list
      5. POST /mcp tools/describe (quant_research_run_diagnostics + deferred qlib + stub)
    Mutates zero state and executes zero jobs.
    """
    base = str(base_url or "").rstrip("/")
    if not base:
        raise ValueError("base_url is required")

    headers = {"Content-Type": "application/json"}
    if auth_token:
        headers["Authorization"] = f"Bearer {auth_token}"

    def _http_json(method: str, path: str, body: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            return json.loads(resp.read().decode("utf-8"))

    caps = _http_json("GET", "/api/research-worker-gateway/capabilities")
    init_resp = _http_json(
        "POST",
        "/mcp",
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": MCP_PROTOCOL_VERSION}},
    )
    ping_resp = _http_json("POST", "/mcp", {"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {}})
    list_resp = _http_json("POST", "/mcp", {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}})
    describe_sm = _http_json(
        "POST",
        "/mcp",
        {"jsonrpc": "2.0", "id": 4, "method": "tools/describe", "params": {"name": TOOL_QUANT_DIAGNOSTICS}},
    )
    describe_qlib = _http_json(
        "POST",
        "/mcp",
        {"jsonrpc": "2.0", "id": 5, "method": "tools/describe", "params": {"name": "qlib"}},
    )
    describe_stub = _http_json(
        "POST",
        "/mcp",
        {"jsonrpc": "2.0", "id": 6, "method": "tools/describe", "params": {"name": "stub"}},
    )

    tools = list((list_resp.get("result") or {}).get("tools") or [])
    tool_names = [str(t.get("name") or "") for t in tools]
    failures: list[str] = []

    if caps.get("production_activation") != "disabled":
        failures.append(f"unexpected production_activation={caps.get('production_activation')!r}")
    server_info = (init_resp.get("result") or {}).get("serverInfo") or {}
    if server_info.get("name") != MCP_SERVER_ID:
        failures.append(f"unexpected serverInfo.name={server_info.get('name')!r}")
    if "result" not in ping_resp:
        failures.append("ping failed")

    # Never allow deferred or stub tools in tools/list.
    for tname in tool_names:
        lower = tname.lower()
        if lower in DEFERRED_WORKER_TOOL_MAP or lower in STUB_WORKER_IDENTITIES or is_forbidden_capability_name(lower):
            failures.append(f"forbidden/deferred/stub tool exposed in tools/list: {tname}")

    if (describe_qlib.get("result") or {}).get("error") != "activation_deferred":
        failures.append("deferred worker 'qlib' did not fail closed with activation_deferred")
    if (describe_stub.get("result") or {}).get("error") != "stub_worker_forbidden":
        failures.append("stub identity 'stub' did not fail closed with stub_worker_forbidden")

    invocable = TOOL_QUANT_DIAGNOSTICS in tool_names
    if invocable:
        sm_tool = next(t for t in tools if t.get("name") == TOOL_QUANT_DIAGNOSTICS)
        meta = sm_tool.get("_meta") or {}
        if meta.get("schema_digest") != QUANT_DIAGNOSTICS_SCHEMA_DIGEST:
            failures.append(f"schema_digest drift: {meta.get('schema_digest')} != {QUANT_DIAGNOSTICS_SCHEMA_DIGEST}")
        if meta.get("tool_version") != TOOL_QUANT_DIAGNOSTICS_VERSION:
            failures.append(f"tool_version drift: {meta.get('tool_version')}")

    if expect_invocable is not None and invocable != expect_invocable:
        failures.append(f"expected invocable={expect_invocable}, got {invocable}")

    return {
        "schema_version": "research_worker_mcp_probe.v1",
        "read_only": True,
        "passed": len(failures) == 0,
        "base_url": base,
        "server_id": server_info.get("name"),
        "server_version": server_info.get("version"),
        "protocol_version": (init_resp.get("result") or {}).get("protocolVersion"),
        "production_activation": caps.get("production_activation"),
        "isolation": caps.get("sandbox_isolation"),
        "tools_listed": tool_names,
        "statsmodels_invocable": invocable,
        "statsmodels_describe": describe_sm.get("result"),
        "deferred_qlib_refusal": describe_qlib.get("result"),
        "stub_refusal": describe_stub.get("result"),
        "pinned_schema_digest": QUANT_DIAGNOSTICS_SCHEMA_DIGEST,
        "failures": failures,
    }


def _cli(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Research Worker Gateway MCP facade probe / stdio runner")
    parser.add_argument("--probe", action="store_true", help="Run read-only acceptance probe against a gateway URL")
    parser.add_argument("--url", default="http://127.0.0.1:8103", help="Research Worker Gateway base URL")
    parser.add_argument("--auth-token", default="", help="Optional bearer auth token")
    args = parser.parse_args(argv)
    if args.probe:
        report = probe_research_worker_mcp(args.url, auth_token=args.auth_token)
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0 if report["passed"] else 1
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(_cli())
