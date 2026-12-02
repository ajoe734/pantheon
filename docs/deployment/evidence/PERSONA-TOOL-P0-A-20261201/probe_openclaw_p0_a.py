#!/usr/bin/env python3
"""PERSONA-TOOL-P0-A-20261201 read-only OpenClaw deployment & capability probe.

Strictly read-only, allowlisted, zero-recurring-job diagnostic probe for managed
dev. Compares repo pins against running Gateway/Adapter images and versions,
extracts per-purpose effective tool surfaces, checks upstream 2026.7.1 native
Tool Search / subagent surfaces, fails closed on secrets, and reports
interrupted stages as explicit unknown/probe_failed (V04 / DoD).
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence


def _load_sibling(name: str):
    path = Path(__file__).resolve().with_name(f"{name}.py")
    spec = importlib.util.spec_from_file_location(f"_p0_a_{name}", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_collectors = _load_sibling("probe_collectors")
_contract = _load_sibling("probe_contract")

collect_raw_from_managed_dev = _collectors.collect_raw_from_managed_dev
TASK_ID = _contract.TASK_ID
SCHEMA_VERSION = _contract.SCHEMA_VERSION
SUMMARY_SCHEMA_VERSION = _contract.SUMMARY_SCHEMA_VERSION
ALLOWED_OBSERVATION_STATUSES = _contract.ALLOWED_OBSERVATION_STATUSES
REQUIRED_OBSERVATION_FIELDS = _contract.REQUIRED_OBSERVATION_FIELDS
EXPECTED_REPO_PINS = _contract.EXPECTED_REPO_PINS
EXPECTED_DAILY_ALLOW = _contract.EXPECTED_DAILY_ALLOW
EXPECTED_DAILY_DENY = _contract.EXPECTED_DAILY_DENY
PANEL_BROKER_ALLOWED_TOOLS = _contract.PANEL_BROKER_ALLOWED_TOOLS
INJECTABLE_FAULTS = _contract.INJECTABLE_FAULTS
RedactionViolationError = _contract.RedactionViolationError
assert_redacted = _contract.assert_redacted
validate_report_contract = _contract.validate_report_contract
summarize_report = _contract.summarize_report


def _make_obs(common: Mapping[str, Any], *, details: dict[str, Any] | None = None, **fields: Any) -> dict[str, Any]:
    if fields.get("status") not in ALLOWED_OBSERVATION_STATUSES:
        raise ValueError(f"invalid observation status: {fields.get('status')!r}")
    row = {**common, **fields}
    if details:
        row["details"] = details
    return row


def analyze_raw_probe(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Build normalized P0-A report, matrix, pin checks, and observations."""
    observed_at = str(raw.get("observed_at") or _collectors.utc_now())
    environment = str(raw.get("environment") or "unknown")
    inject_fault = raw.get("inject_fault")

    bff_wrap, fe_wrap, remote_wrap = raw.get("bff_version") or {}, raw.get("fe_manifest") or {}, raw.get("remote") or {}
    bff_ok = bff_wrap.get("status") == "ok" and isinstance(bff_wrap.get("body"), Mapping)
    fe_ok = fe_wrap.get("status") == "ok" and isinstance(fe_wrap.get("body"), Mapping)
    remote_ok = remote_wrap.get("status") == "ok" and isinstance(remote_wrap.get("body"), Mapping)

    bff_body = bff_wrap.get("body") if bff_ok else {}
    fe_body = fe_wrap.get("body") if fe_ok else {}
    remote_body = remote_wrap.get("body") if remote_ok else {}
    containers = remote_body.get("containers") if isinstance(remote_body.get("containers"), Mapping) else {}
    gw_c = containers.get("pantheon-openclaw-gateway-1") or {}
    ad_c = containers.get("pantheon-openclaw-gateway-adapter-1") or {}
    bff_c = containers.get("pantheon-operator-bff-1") or {}
    gw_probe = remote_body.get("gateway_probe") if isinstance(remote_body.get("gateway_probe"), Mapping) else {}
    ad_probe = remote_body.get("adapter_probe") if isinstance(remote_body.get("adapter_probe"), Mapping) else {}
    gw_ok = remote_ok and gw_probe.get("status") == "verified"
    ad_ok = remote_ok and ad_probe.get("status") == "verified"

    fe_adm = fe_body.get("releaseAdmission") or {}
    pantheon_sha = str(
        bff_body.get("source_commit_sha") or (fe_adm.get("backend") or {}).get("commitSha")
        or (bff_c.get("image_labels") or {}).get("org.opencontainers.image.revision") or "unknown"
    )
    deployment_id = str((fe_adm.get("controller") or {}).get("runId") or fe_body.get("releaseName") or "unknown")
    gateway_image_id = str(gw_c.get("image_id") or "unknown")
    gw_digests = gw_c.get("image_repo_digests") or []
    gateway_digest = str(gw_digests[0]) if gw_digests else "unknown"
    gw_labels = gw_c.get("image_labels") or {}
    upstream_tag = str(gw_labels.get("org.opencontainers.image.version") or "unknown")
    upstream_commit = str(gw_labels.get("org.opencontainers.image.revision") or "unknown")
    adapter_image_id = str(ad_c.get("image_id") or "unknown")
    openclaw_cli_version = str(ad_probe.get("openclaw_cli_version") or "unknown") if ad_ok else "unknown"

    common = {
        "environment": environment, "pantheon_sha": pantheon_sha, "deployment_id": deployment_id,
        "gateway_image_id": gateway_image_id, "gateway_digest": gateway_digest, "upstream_tag": upstream_tag,
        "upstream_commit": upstream_commit, "adapter_image_id": adapter_image_id,
        "openclaw_cli_version": openclaw_cli_version, "observed_at": observed_at,
        "evidence_ref": f"docs/deployment/evidence/{TASK_ID}/live_probe_summary.json",
    }
    degraded = [
        f"{label}:{wrap.get('error', 'probe_failed')}"
        for cond, label, wrap in (
            (not bff_ok, "bff_version", bff_wrap), (not fe_ok, "fe_manifest", fe_wrap),
            (not remote_ok, "remote_host", remote_wrap),
            (remote_ok and not gw_ok, "gateway_probe", gw_probe), (remote_ok and not ad_ok, "adapter_probe", ad_probe),
        )
        if cond
    ]

    observations: list[dict[str, Any]] = []
    if not gw_ok:
        err = gw_probe.get("error") or remote_wrap.get("error") or "gateway_unreachable"
        for purpose in ("daily_cycle", "panel_interpretation", "consultation", "research_child"):
            observations.append(_make_obs(
                common, runner="unknown", agent_id="unknown", purpose=purpose,
                effective_profile_revision="unknown", tool_id="unknown", tool_source="unknown",
                schema_digest="unknown", sandbox_state="unknown", spawn_result="probe_failed",
                announce_result="unknown", status="unknown", details={"probe_error": err},
            ))
    else:
        cfg = gw_probe.get("gateway_config_allowlisted") or {}
        agents, sessions = cfg.get("agents_list") or [], gw_probe.get("observed_sessions") or {}
        plug_sha = str((gw_probe.get("plugin_build") or {}).get("dist_src_index_sha256") or "unknown")
        defaults_model = (cfg.get("agents_defaults") or {}).get("model") or {}
        primary_default = defaults_model.get("primary") if isinstance(defaults_model, Mapping) else str(defaults_model)
        dist_caps = gw_probe.get("upstream_dist_capabilities") or {}
        trading = [a for a in agents if str(a.get("id", "")).startswith("persona-") and not str(a.get("id", "")).startswith("persona-opinion-")]
        active_4tool = [a for a in trading if sorted((a.get("tools") or {}).get("allow") or []) == sorted(EXPECTED_DAILY_ALLOW)]
        consult_agents = [a for a in agents if str(a.get("id", "")).startswith("consult-")]
        research_children = [a for a in agents if re.search(r"(child|research|subagent)", str(a.get("id", "")), re.I)]

        if active_4tool:
            for pa in active_4tool:
                aid = str(pa["id"])
                distinct = (sessions.get(aid) or {}).get("distinct_runtime_observations") or []
                for obs in distinct or [None]:
                    if obs is None:
                        observations.append(_make_obs(
                            common, runner=f"configured:{primary_default}", agent_id=aid, purpose="daily_cycle",
                            effective_profile_revision="governed-persona-4tool-v1",
                            tool_id=",".join((pa.get("tools") or {}).get("allow") or []),
                            tool_source="gateway:openclaw.json(allowlisted)+pantheon-persona-tools@1.0.0",
                            schema_digest=plug_sha, sandbox_state=json.dumps(pa.get("sandbox")),
                            spawn_result="unavailable:not_in_persona_allowlist",
                            announce_result="unknown:pending_p0_c_live_spawn", status="verified",
                            details={"no_recorded_sessions_yet": True},
                        ))
                        continue
                    harness = "cli-backend" if (obs.get("cli_session_ids_keys") or []) else "openclaw-embedded"
                    t_names, sb = obs.get("system_prompt_tool_names"), obs.get("system_prompt_sandbox")
                    observations.append(_make_obs(
                        common, runner=f"{harness}:{obs.get('model_provider') or 'unknown'}/{obs.get('model') or 'unknown'}",
                        agent_id=aid, purpose="daily_cycle", effective_profile_revision="governed-persona-4tool-v1",
                        tool_id=",".join(t_names) if isinstance(t_names, list) else "unknown",
                        tool_source="gateway:systemPromptReport+pantheon-persona-tools@1.0.0", schema_digest=plug_sha,
                        sandbox_state=json.dumps(sb, sort_keys=True) if sb is not None else "unknown",
                        spawn_result="unavailable:not_in_persona_allowlist", announce_result="unknown:pending_p0_c_live_spawn",
                        status="verified" if isinstance(t_names, list) else "unknown",
                        details={
                            "session_observations_count": obs.get("count", 0),
                            "config_allow": (pa.get("tools") or {}).get("allow"),
                            "config_deny": (pa.get("tools") or {}).get("deny"),
                            "config_exec": (pa.get("tools") or {}).get("exec"),
                            "tool_search_configured": bool(cfg.get("tools_tool_search")),
                            "native_tool_search_supported_by_runner": harness == "openclaw-embedded",
                        },
                    ))
        else:
            observations.append(_make_obs(
                common, runner="unknown", agent_id="none", purpose="daily_cycle", effective_profile_revision="unknown",
                tool_id="none", tool_source="gateway:openclaw.json(allowlisted)", schema_digest=plug_sha,
                sandbox_state="unknown", spawn_result="unavailable", announce_result="unknown", status="unavailable",
            ))

        broker_summary = (ad_probe.get("broker_sqlite_summary") or {}) if ad_ok else {}
        observations.append(_make_obs(
            common, runner=f"openclaw-embedded:{primary_default}",
            agent_id=str(active_4tool[0]["id"]) if active_4tool else "unknown",
            purpose="panel_interpretation", effective_profile_revision="persona-broker-panel-recall-only-v1",
            tool_id=",".join(PANEL_BROKER_ALLOWED_TOOLS) if ad_ok else "unknown",
            tool_source="adapter:persona_tool_broker(PANEL_ALLOWED_TOOLS)+gateway:persona-*", schema_digest=plug_sha,
            sandbox_state='{"mode": "off", "sandboxed": false}',
            spawn_result="not_supported:panel_interpretation_recall_only",
            announce_result="not_supported:panel_interpretation_recall_only",
            status="verified" if ad_ok else "unknown",
            details={
                "gateway_agent_surface_shared_with_daily": EXPECTED_DAILY_ALLOW,
                "broker_enforced_allowed_tools": PANEL_BROKER_ALLOWED_TOOLS,
                "broker_enforced_refused_tools": ["persona_mental_model_read", "persona_proposal_submit"],
                "broker_observed_runs": [r for r in (broker_summary.get("runs_by_purpose") or []) if r.get("purpose") == "panel_interpretation"],
                "broker_observed_calls": [c for c in (broker_summary.get("calls_by_purpose_tool_outcome") or []) if c.get("purpose") == "panel_interpretation"],
                "adapter_probe_ok": ad_ok,
            },
        ))

        if consult_agents:
            for ca in consult_agents[:4]:
                cid = str(ca["id"])
                sinfo = sessions.get(cid) or {}
                distinct = sinfo.get("distinct_runtime_observations") or []
                latest = distinct[0] if distinct else {}
                t_names, sb = latest.get("system_prompt_tool_names"), latest.get("system_prompt_sandbox")
                ctools = ca.get("tools") or {}
                deny_all_ok = (
                    ctools.get("deny") == ["*"] and ctools.get("allow") in ([], None)
                    and (ctools.get("exec") or {}).get("security") == "deny" and ca.get("skills") == []
                    and ca.get("contextInjection") == "never" and (ca.get("memorySearch") or {}).get("enabled") is False
                )
                verified_empty = isinstance(t_names, list) and len(t_names) == 0 and deny_all_ok
                observations.append(_make_obs(
                    common, runner=f"openclaw-embedded:{latest.get('model_provider') or 'anthropic'}/{latest.get('model') or 'claude-opus-4-8'}",
                    agent_id=cid, purpose="consultation", effective_profile_revision="consult-deny-all-v1",
                    tool_id="" if verified_empty else (",".join(t_names) if isinstance(t_names, list) else "unknown"),
                    tool_source="gateway:systemPromptReport+consult_agent_provisioning(deny-all)", schema_digest="deny-all:empty",
                    sandbox_state=json.dumps(sb, sort_keys=True) if sb is not None else "unknown",
                    spawn_result="not_supported:consultation_deny_all", announce_result="not_supported:consultation_deny_all",
                    status="verified" if (verified_empty or (deny_all_ok and not distinct)) else "unknown",
                    details={"verified_empty_proven": verified_empty, "deny_all_config_valid": deny_all_ok, "observed_session_count": sinfo.get("total_sessions", 0)},
                ))
        else:
            observations.append(_make_obs(
                common, runner="unknown", agent_id="none", purpose="consultation", effective_profile_revision="unknown",
                tool_id="unknown", tool_source="gateway:openclaw.json(allowlisted)", schema_digest="unknown",
                sandbox_state="unknown", spawn_result="not_supported", announce_result="not_supported", status="unavailable",
            ))

        if research_children:
            for rca in research_children:
                observations.append(_make_obs(
                    common, runner=f"configured:{rca.get('model') or primary_default}", agent_id=str(rca["id"]),
                    purpose="research_child", effective_profile_revision="provisioned",
                    tool_id=",".join((rca.get("tools") or {}).get("allow") or []),
                    tool_source="gateway:openclaw.json(allowlisted)", schema_digest="unknown",
                    sandbox_state=json.dumps(rca.get("sandbox")), spawn_result="unknown", announce_result="unknown", status="verified",
                ))
        else:
            observations.append(_make_obs(
                common, runner="unprovisioned", agent_id="pending-p0-c", purpose="research_child",
                effective_profile_revision="pending-p0-c", tool_id="none", tool_source="gateway:openclaw.json(allowlisted)",
                schema_digest="none", sandbox_state="unprovisioned", spawn_result="unavailable:research_child_not_provisioned",
                announce_result="unavailable:research_child_not_provisioned", status="unavailable",
                details={"note": "No read-only research child agent exists in agents.list yet; pending P0-C provisioning."},
            ))

        main_tools = ((sessions.get("main") or {}).get("distinct_runtime_observations") or [{}])[0].get("system_prompt_tool_names") or []
        observations.extend([
            _make_obs(
                common, runner="openclaw-embedded:anthropic/claude-opus-4-8,openai-api/gpt-6.2-sol,openai-api-2/gpt-6.2-sol",
                agent_id="persona-*", purpose="native_discovery_and_delegation",
                effective_profile_revision="tools.toolSearch=unset;persona-allow=4tools",
                tool_id=",".join(dist_caps.get("embedded_tool_search_tool_ids") or ["unknown"]),
                tool_source="openclaw@2026.7.1:/app/dist/tool-search+openclaw-tools", schema_digest=upstream_commit,
                sandbox_state='{"mode": "off", "sandboxed": false}',
                spawn_result="unavailable:supported_in_gateway_runtime_main_not_enabled_for_persona",
                announce_result="unknown:pending_p0_c_live_spawn",
                status="unavailable" if dist_caps.get("embedded_tool_search_modes") else "unknown",
                details={
                    "gateway_dist_tool_search_modes": dist_caps.get("embedded_tool_search_modes"),
                    "gateway_dist_subagent_tools": dist_caps.get("subagent_tools_present_in_dist"),
                    "main_observed_subagent_tools": [t for t in main_tools if t in ("agents_list", "sessions_spawn", "sessions_yield", "subagents")],
                    "configured_tools_toolSearch": cfg.get("tools_tool_search"), "configured_mcp": cfg.get("mcp_configured"),
                    "testable_path_for_p0_c": bool(dist_caps.get("embedded_tool_search_modes") and dist_caps.get("subagent_tools_present_in_dist")),
                },
            ),
            _make_obs(
                common, runner="cli-backend:claude-cli", agent_id="persona-*", purpose="native_discovery_and_delegation",
                effective_profile_revision="OPENCLAW-CLI-TOOLSEARCH-ONLY-20261009", tool_id="ToolSearch,mcp__openclaw__*",
                tool_source="agents.defaults.cliBackends.claude-cli", schema_digest=upstream_commit,
                sandbox_state="not_applicable", spawn_result="not_supported:cli_runtime_excluded_from_persona_model_chain",
                announce_result="not_supported:cli_runtime_excluded_from_persona_model_chain", status="not_supported",
                details={"configured_cli_args": ((cfg.get("agents_defaults") or {}).get("cliBackends") or {}).get("claude-cli", {}).get("args")},
            ),
            _make_obs(
                common, runner="codex-plugin:openai/*", agent_id="persona-*", purpose="native_discovery_and_delegation",
                effective_profile_revision="codex-dynamic-tool-bridge",
                tool_id=",".join(dist_caps.get("codex_always_direct_dynamic_tools") or ["unknown"]),
                tool_source="openclaw@2026.7.1:/app/dist/provider-capabilities", schema_digest=upstream_commit,
                sandbox_state="unknown", spawn_result="unknown:no_active_persona_codex_session_observed",
                announce_result="unknown:no_active_persona_codex_session_observed", status="unknown",
                details={"codex_dynamic_tool_namespace": dist_caps.get("codex_dynamic_tool_namespace")},
            ),
        ])

    flags = ad_probe.get("allowlisted_flags") or {}
    pin_comparison = _contract.build_pin_comparison(
        pantheon_sha=pantheon_sha, deployment_id=deployment_id, gw_c=gw_c, ad_c=ad_c,
        gw_probe=gw_probe, ad_probe=ad_probe, gw_ok=gw_ok, ad_ok=ad_ok,
        gateway_image_id=gateway_image_id, adapter_image_id=adapter_image_id,
        upstream_tag=upstream_tag, upstream_commit=upstream_commit, openclaw_cli_version=openclaw_cli_version,
    )
    legacy_drifted = [
        str(a["id"]) for a in ((gw_probe.get("gateway_config_allowlisted") or {}).get("agents_list") or [])
        if gw_ok and str(a.get("id", "")).startswith("persona-") and not str(a.get("id", "")).startswith("persona-opinion-")
        and sorted((a.get("tools") or {}).get("allow") or []) != sorted(EXPECTED_DAILY_ALLOW)
    ]

    report = {
        "schema_version": SCHEMA_VERSION, "task_id": TASK_ID, "observed_at": observed_at,
        "environment": environment, "inject_fault": inject_fault,
        "probe_status": "degraded_probe_failed" if degraded else "ok",
        "probe_degraded_reasons": degraded, "pin_comparison": pin_comparison,
        "release_manifests": {
            "bff_version": bff_body if bff_ok else {"status": "probe_failed", "error": bff_wrap.get("error")},
            "fe_deployment_summary": {
                "releaseName": fe_body.get("releaseName"), "deploymentState": fe_body.get("deploymentState"),
                "backendCommit": (fe_adm.get("backend") or {}).get("commitSha"),
                "frontendCommit": (fe_adm.get("frontend") or {}).get("commitSha"),
                "controllerRunId": (fe_adm.get("controller") or {}).get("runId"), "acceptedAt": fe_body.get("acceptedAt"),
            } if fe_ok else {"status": "probe_failed", "error": fe_wrap.get("error")},
            "acceptance_latest": remote_body.get("acceptance_latest") if remote_ok else {"status": "probe_failed"},
            "compose_override_summary": remote_body.get("compose_override_summary") if remote_ok else {"status": "probe_failed"},
        },
        "plugin_identity": {"build": gw_probe.get("plugin_build"), "runtime_inspect": gw_probe.get("plugin_runtime_inspect")} if gw_ok else {"status": "probe_failed"},
        "adapter_runtime_summary": {
            "allowlisted_flags": flags,
            "upstream_capabilities_status": (((ad_probe.get("http_capabilities") or {}).get("body") or {}).get("upstream") or {}).get("capabilities_status"),
            "broker_sqlite_summary": ad_probe.get("broker_sqlite_summary"),
        } if ad_ok else {"status": "probe_failed"},
        "legacy_drifted_persona_agents": legacy_drifted, "observations": observations,
    }
    assert_redacted(report)
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PERSONA-TOOL-P0-A read-only OpenClaw deployment & capability probe.")
    parser.add_argument("--target-host", default="35.194.154.62")
    parser.add_argument("--ssh-user", default="chloe_ong_dev_cctech_support_com")
    parser.add_argument("--ssh-key", default="~/.ssh/google_compute_engine")
    parser.add_argument("--known-hosts", default="~/.ssh/known_hosts")
    parser.add_argument("--bff-url", default="https://api.dev.mvl-cap.tw")
    parser.add_argument("--fe-url", default="https://app.dev.mvl-cap.tw")
    parser.add_argument("--fixture-json", default="", help="Load raw probe JSON instead of querying network/SSH.")
    parser.add_argument("--inject-fault", default="", choices=["", *sorted(INJECTABLE_FAULTS)], help="Inject a read-only probe stage fault.")
    parser.add_argument("--json-out", default="", help="Write full redacted JSON report to path.")
    parser.add_argument("--summary-out", default="", help="Write concise digest-referenced summary JSON (<400 lines) to path.")
    args = parser.parse_args(argv)

    if args.fixture_json:
        raw = json.loads(Path(args.fixture_json).read_text(encoding="utf-8"))
        if args.inject_fault:
            raw = json.loads(json.dumps(raw))
            raw["inject_fault"] = args.inject_fault
            for k in ("bff_version", "fe_manifest"):
                if args.inject_fault in (k, "all"):
                    raw[k] = {"status": "probe_failed", "error": f"injected_fault:{k}"}
            if args.inject_fault in ("remote_host", "all"):
                raw["remote"] = {"status": "probe_failed", "error": "injected_fault:remote_host"}
            elif args.inject_fault in ("gateway_probe", "adapter_probe") and isinstance((raw.get("remote") or {}).get("body"), dict):
                raw["remote"]["body"][args.inject_fault] = {"status": "probe_failed", "error": f"injected_fault:{args.inject_fault}"}
    else:
        raw = collect_raw_from_managed_dev(
            target_host=args.target_host, ssh_user=args.ssh_user, ssh_key=args.ssh_key,
            known_hosts=args.known_hosts, bff_url=args.bff_url, fe_url=args.fe_url, inject_fault=args.inject_fault,
        )

    report = analyze_raw_probe(raw)
    errors = validate_report_contract(report)
    if errors:
        print("CONTRACT_VALIDATION_FAILED:", "; ".join(errors), file=sys.stderr)
        return 2

    rendered = json.dumps(report, indent=2, sort_keys=True) + "\n"
    raw_bytes = rendered.encode("utf-8")
    digest = hashlib.sha256(raw_bytes).hexdigest()
    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    if args.summary_out:
        summary = summarize_report(report, full_report_sha256=digest, full_report_bytes=len(raw_bytes))
        sum_path = Path(args.summary_out)
        sum_path.parent.mkdir(parents=True, exist_ok=True)
        sum_path.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if not args.json_out and not args.summary_out:
        sys.stdout.write(rendered)

    return 0 if report["probe_status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
