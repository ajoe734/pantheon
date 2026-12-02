"""Schema constants, fail-closed redaction, contract validation, and summary builder for P0-A."""
from __future__ import annotations

import re
from typing import Any, Mapping

TASK_ID = "PERSONA-TOOL-P0-A-20261201"
SCHEMA_VERSION = "pantheon.persona-tool.p0-a-probe.v1"
SUMMARY_SCHEMA_VERSION = "pantheon.persona-tool.p0-a-probe-summary.v1"

ALLOWED_OBSERVATION_STATUSES = frozenset(
    {"verified", "not_supported", "unavailable", "probe_failed", "unknown"}
)
REQUIRED_OBSERVATION_FIELDS = (
    "environment", "pantheon_sha", "deployment_id", "gateway_image_id", "gateway_digest",
    "upstream_tag", "upstream_commit", "adapter_image_id", "openclaw_cli_version", "runner",
    "agent_id", "purpose", "effective_profile_revision", "tool_id", "tool_source",
    "schema_digest", "sandbox_state", "spawn_result", "announce_result", "observed_at",
    "evidence_ref", "status",
)
EXPECTED_REPO_PINS = {
    "compose_gateway_image": "pantheon-openclaw-gateway:2026.7.1",
    "upstream_base_image": "ghcr.io/openclaw/openclaw:2026.7.1",
    "upstream_tag": "v2026.7.1",
    "upstream_commit": "2d2ddc43d0dcf71f31283d780f9fe9ff4cc04fe4",
    "gateway_claude_cli_npm": "2.1.216",
    "gateway_gemini_cli_npm": "0.51.0",
    "adapter_codex_cli_npm": "0.136.0",
    "adapter_claude_cli_npm": "2.1.161",
}
EXPECTED_DAILY_ALLOW = ["read", "persona_proposal_submit", "persona_memory_recall", "persona_mental_model_read"]
EXPECTED_DAILY_DENY = ["exec", "process", "write", "edit", "apply_patch", "browser", "web_fetch", "web_search"]
PANEL_BROKER_ALLOWED_TOOLS = ["persona_memory_recall"]
INJECTABLE_FAULTS = frozenset({"bff_version", "fe_manifest", "remote_host", "gateway_probe", "adapter_probe", "all"})

_SAFE_METADATA_KEYS = frozenset({
    "persona_tool_broker_token_present", "human_approval_configured", "auth_profiles_metadata",
    "auth_order", "auth_mode", "auth_stub", "assistant_service_auth", "assistant_credential_mounts",
    "authheader", "vite_bff_embedded_bearer_token",
})
_SECRET_KEY_RE = re.compile(
    r"(token|secret|password|passwd|api[_-]?key|private[_-]?key|authorization|cookie|bearer)", re.I
)
_SECRET_VALUE_RE = re.compile(
    r"(sk-[A-Za-z0-9_-]{12,}|Bearer\s+[A-Za-z0-9._-]{10,}|-----BEGIN\s+[A-Z ]*PRIVATE KEY-----|"
    r"gh[pousr]_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}|eyJ[A-Za-z0-9_-]{15,}\.eyJ[A-Za-z0-9_-]{10,})"
)


class RedactionViolationError(ValueError):
    """Raised when a secret-like key or value is detected in probe output."""


def assert_redacted(obj: Any, path: str = "$") -> None:
    """Fail closed if any secret-like key or value appears in probe output."""
    if isinstance(obj, Mapping):
        for key, value in obj.items():
            key_s = str(key)
            child = f"{path}.{key_s}"
            if key_s.lower() not in _SAFE_METADATA_KEYS and _SECRET_KEY_RE.search(key_s):
                raise RedactionViolationError(f"forbidden secret-like key at {child}")
            assert_redacted(value, child)
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            assert_redacted(item, f"{path}[{idx}]")
    elif isinstance(obj, str) and _SECRET_VALUE_RE.search(obj):
        raise RedactionViolationError(f"forbidden secret-like value at {path}")


def validate_report_contract(report: Mapping[str, Any]) -> list[str]:
    """Verify observation schema, status enum, and redaction invariants."""
    errors: list[str] = []
    try:
        assert_redacted(report)
    except RedactionViolationError as exc:
        errors.append(str(exc))
    observations = report.get("observations")
    if not isinstance(observations, list) or not observations:
        return errors + ["observations must be a non-empty list"]
    for idx, obs in enumerate(observations):
        if not isinstance(obs, Mapping):
            errors.append(f"observation[{idx}] is not a mapping")
            continue
        missing = [k for k in REQUIRED_OBSERVATION_FIELDS if k not in obs]
        if missing:
            errors.append(f"observation[{idx}] missing fields: {','.join(missing)}")
        if obs.get("status") not in ALLOWED_OBSERVATION_STATUSES:
            errors.append(f"observation[{idx}] invalid status: {obs.get('status')!r}")
    return errors


def build_pin_comparison(
    *,
    pantheon_sha: str,
    deployment_id: str,
    gw_c: Mapping[str, Any],
    ad_c: Mapping[str, Any],
    gw_probe: Mapping[str, Any],
    ad_probe: Mapping[str, Any],
    gw_ok: bool,
    ad_ok: bool,
    gateway_image_id: str,
    adapter_image_id: str,
    upstream_tag: str,
    upstream_commit: str,
    openclaw_cli_version: str,
) -> dict[str, Any]:
    """Compare repo pins against observed deployed gateway/adapter runtime versions."""
    flags = ad_probe.get("allowlisted_flags") or {}
    return {
        "repo_pins": EXPECTED_REPO_PINS,
        "deployed": {
            "pantheon_sha": pantheon_sha, "deployment_id": deployment_id,
            "gateway_config_image": gw_c.get("config_image") if gw_c else "unknown",
            "gateway_image_id": gateway_image_id, "gateway_image_created": gw_c.get("image_created") if gw_c else "unknown",
            "gateway_upstream_version_label": upstream_tag, "gateway_upstream_commit_label": upstream_commit,
            "gateway_openclaw_version": gw_probe.get("openclaw_version") if gw_ok else "unknown",
            "gateway_node_version": gw_probe.get("node_version") if gw_ok else "unknown",
            "gateway_claude_cli_version": gw_probe.get("claude_cli_version") if gw_ok else "unknown",
            "gateway_gemini_cli_version": gw_probe.get("gemini_cli_version") if gw_ok else "unknown",
            "adapter_image_id": adapter_image_id, "adapter_image_created": ad_c.get("image_created") if ad_c else "unknown",
            "adapter_image_labels": ad_c.get("image_labels") if ad_c else {},
            "adapter_openclaw_cli_version": openclaw_cli_version,
            "adapter_openclaw_node_version": ad_probe.get("openclaw_isolated_node_version") if ad_ok else "unknown",
            "adapter_system_node_version": ad_probe.get("system_node_version") if ad_ok else "unknown",
            "adapter_codex_cli_version": ad_probe.get("codex_cli_version") if ad_ok else "unknown",
            "adapter_claude_cli_version": ad_probe.get("claude_cli_version") if ad_ok else "unknown",
            "adapter_python_version": ad_probe.get("python_version") if ad_ok else "unknown",
        },
        "checks": {
            "gateway_matches_upstream_tag": (upstream_tag == "2026.7.1") if gw_ok else None,
            "gateway_matches_upstream_commit": (upstream_commit == EXPECTED_REPO_PINS["upstream_commit"]) if gw_ok else None,
            "gateway_adapter_openclaw_version_match": (
                gw_probe.get("openclaw_version") == ad_probe.get("openclaw_cli_version") == "OpenClaw 2026.7.1"
            ) if (gw_ok and ad_ok) else None,
            "gateway_config_preserved_unchanged": gw_probe.get("config_unchanged") if gw_ok else None,
            "execution_gates_fail_closed": all(flags.get(k) == "false" for k in (
                "OPENCLAW_PAPER_ADAPTER_ENABLED", "OPENCLAW_LIVE_ADAPTER_ENABLED", "OPENCLAW_CANARY_ADAPTER_ENABLED",
                "OPENCLAW_PRODUCTION_BROKER_ENABLED", "OPENCLAW_CAPITAL_BINDING_ENABLED",
            )) if ad_ok else None,
        },
    }


def summarize_report(report: Mapping[str, Any], *, full_report_sha256: str, full_report_bytes: int) -> dict[str, Any]:
    """Create a concise (<400-line) digest-referenced summary of a full probe report."""
    grouped: dict[tuple[str, ...], dict[str, Any]] = {}
    for obs in report.get("observations") or []:
        key = (
            str(obs.get("purpose")), str(obs.get("runner")), str(obs.get("status")),
            str(obs.get("effective_profile_revision")), str(obs.get("tool_id")),
            str(obs.get("spawn_result")), str(obs.get("announce_result")),
        )
        if key not in grouped:
            grouped[key] = {
                "purpose": key[0], "runner": key[1], "status": key[2], "profile": key[3],
                "tool_id": key[4], "spawn_result": key[5], "announce_result": key[6],
                "sandbox_state": obs.get("sandbox_state"), "agents": [], "observation_count": 0,
            }
            det = obs.get("details") or {}
            if "verified_empty_proven" in det:
                grouped[key]["verified_empty_proven"] = det["verified_empty_proven"]
        entry = grouped[key]
        aid = str(obs.get("agent_id"))
        if aid not in entry["agents"]:
            entry["agents"].append(aid)
        entry["observation_count"] += 1

    pin = report.get("pin_comparison") or {}
    rel = report.get("release_manifests") or {}
    ad = report.get("adapter_runtime_summary") or {}
    broker = ad.get("broker_sqlite_summary") if isinstance(ad, Mapping) else None
    summary = {
        "schema_version": SUMMARY_SCHEMA_VERSION, "task_id": report.get("task_id"),
        "observed_at": report.get("observed_at"), "environment": report.get("environment"),
        "inject_fault": report.get("inject_fault"), "probe_status": report.get("probe_status"),
        "probe_degraded_reasons": report.get("probe_degraded_reasons"),
        "full_report_digest": {
            "sha256": full_report_sha256, "bytes": full_report_bytes,
            "observation_count": len(report.get("observations") or []),
            "contract_errors": 0,
        },
        "pin_checks": pin.get("checks"), "deployed_versions": pin.get("deployed"),
        "release_manifests": {
            "bff_commit": (rel.get("bff_version") or {}).get("source_commit_sha") or (rel.get("bff_version") or {}).get("status"),
            "fe_release": (rel.get("fe_deployment_summary") or {}).get("releaseName") or (rel.get("fe_deployment_summary") or {}).get("status"),
            "acceptance_state": (rel.get("acceptance_latest") or {}).get("acceptance") or (rel.get("acceptance_latest") or {}).get("status"),
        },
        "plugin_identity": report.get("plugin_identity"),
        "adapter_summary": {
            "upstream_capabilities_status": ad.get("upstream_capabilities_status"),
            "runs_by_purpose": (broker or {}).get("runs_by_purpose"),
            "calls_by_purpose_tool_outcome": (broker or {}).get("calls_by_purpose_tool_outcome"),
        } if ad.get("status") != "probe_failed" else ad,
        "legacy_drifted_persona_agents": report.get("legacy_drifted_persona_agents"),
        "observation_groups": list(grouped.values()),
    }
    assert_redacted(summary)
    return summary
