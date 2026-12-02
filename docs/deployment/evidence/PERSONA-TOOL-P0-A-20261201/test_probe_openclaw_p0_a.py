"""Unit, negative, fault-injection, and redaction tests for PERSONA-TOOL-P0-A probe."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

PROBE_DIR = Path(__file__).resolve().parent
PROBE_PATH = PROBE_DIR / "probe_openclaw_p0_a.py"


def _load_probe_module():
    spec = importlib.util.spec_from_file_location("_probe_openclaw_p0_a", PROBE_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


probe = _load_probe_module()


def _sample_raw_payload() -> dict[str, Any]:
    return {
        "observed_at": "2026-12-02T03:00:00+00:00",
        "environment": "managed-dev (35.194.154.62)",
        "inject_fault": None,
        "bff_version": {
            "status": "ok",
            "http_status": 200,
            "body": {
                "service": "operator-bff",
                "source_commit_sha": "03152507ee1dc5082545de37e78b81cfd108f933",
                "image_digest": "sha256:878f05e0d2d7f301115c514319e8bd65caade7ab1d4dd7352b2fe5c26a770c59",
                "environment": "dev",
            },
        },
        "fe_manifest": {
            "status": "ok",
            "http_status": 200,
            "body": {
                "releaseName": "20261202T024744Z-test",
                "deploymentState": "accepted",
                "acceptedAt": "2026-12-02T02:51:42Z",
                "releaseAdmission": {
                    "controller": {"runId": "46783411267"},
                    "backend": {"commitSha": "03152507ee1dc5082545de37e78b81cfd108f933"},
                    "frontend": {"commitSha": "78b7d39fb0b73a824d0f1e4d852b2c8fb085b990"},
                },
            },
        },
        "remote": {
            "status": "ok",
            "body": {
                "observed_at": "2026-12-02T03:00:00+00:00",
                "hostname": "pantheon-dev-deploy",
                "acceptance_latest": {"acceptance": "failed", "failed_ids": ["probe:discovery-pipeline"]},
                "compose_override_summary": {},
                "containers": {
                    "pantheon-openclaw-gateway-1": {
                        "status": "verified",
                        "config_image": "pantheon-openclaw-gateway:2026.7.1",
                        "image_id": "sha256:fe74b4e37b9931d58b03721b3560a29e6f6152a32b7c32acd05679db29ba152c",
                        "image_created": "2026-12-02T01:15:36Z",
                        "image_repo_digests": [
                            "pantheon-openclaw-gateway@sha256:fe74b4e37b9931d58b03721b3560a29e6f6152a32b7c32acd05679db29ba152c"
                        ],
                        "image_labels": {
                            "org.opencontainers.image.version": "2026.7.1",
                            "org.opencontainers.image.revision": "2d2ddc43d0dcf71f31283d780f9fe9ff4cc04fe4",
                        },
                    },
                    "pantheon-openclaw-gateway-adapter-1": {
                        "status": "verified",
                        "config_image": "pantheon-openclaw-gateway-adapter",
                        "image_id": "sha256:e6171466c40d1bd025335d8a090df554a0cfd60947651e1c9cfea84c857d9935",
                        "image_created": "2026-12-02T01:19:41Z",
                        "image_labels": {},
                    },
                    "pantheon-operator-bff-1": {
                        "status": "verified",
                        "image_id": "sha256:878f05e0d2d7f301115c514319e8bd65caade7ab1d4dd7352b2fe5c26a770c59",
                        "image_labels": {"org.opencontainers.image.revision": "03152507ee1dc5082545de37e78b81cfd108f933"},
                    },
                },
                "gateway_probe": {
                    "status": "verified",
                    "node_version": "v24.16.0",
                    "openclaw_version": "OpenClaw 2026.7.1",
                    "claude_cli_version": "2.1.216 (Claude Code)",
                    "gemini_cli_version": "0.51.0",
                    "persona_tool_broker_token_present": True,
                    "config_unchanged": True,
                    "plugin_build": {
                        "package_version": "1.0.0",
                        "manifest_sha256": "88ae35b0df31cce10ff0312c4660a8585905c59207c78049307f2340ae2e1c38",
                        "dist_src_index_sha256": "b86aed5c209ed0b5d957e68dd1cf42f58fb2443a694b61db258a6a8d721b5e55",
                    },
                    "plugin_runtime_inspect": {
                        "id": "pantheon-persona-tools",
                        "status": "loaded",
                        "enabled": True,
                        "toolNames": ["persona_memory_recall", "persona_mental_model_read", "persona_proposal_submit"],
                        "hookCount": 1,
                    },
                    "gateway_config_allowlisted": {
                        "tools_keys": [],
                        "tools_tool_search": None,
                        "mcp_configured": False,
                        "agents_defaults": {
                            "model": {"primary": "anthropic/claude-opus-4-8", "fallbacks": ["openai-api/gpt-6.2-sol"]},
                            "cliBackends": {"claude-cli": {"command": "claude", "args": ["--tools", "ToolSearch"]}},
                        },
                        "agents_list": [
                            {
                                "id": "persona-active-1",
                                "tools": {
                                    "allow": list(probe.EXPECTED_DAILY_ALLOW),
                                    "deny": list(probe.EXPECTED_DAILY_DENY),
                                    "exec": {"security": "deny", "ask": "always"},
                                },
                                "sandbox": None,
                            },
                            {
                                "id": "persona-legacy-drift",
                                "tools": {
                                    "allow": ["read", "persona_proposal_submit"],
                                    "deny": list(probe.EXPECTED_DAILY_DENY),
                                    "exec": {"security": "deny", "ask": "always"},
                                },
                                "sandbox": None,
                            },
                            {
                                "id": "consult-abc123-persona-active-1",
                                "skills": [],
                                "contextInjection": "never",
                                "memorySearch": {"enabled": False, "sources": []},
                                "tools": {"allow": [], "deny": ["*"], "exec": {"security": "deny", "ask": "always"}},
                                "sandbox": None,
                            },
                        ],
                    },
                    "observed_sessions": {
                        "persona-active-1": {
                            "total_sessions": 2,
                            "distinct_runtime_observations": [
                                {
                                    "model_provider": "anthropic",
                                    "model": "claude-opus-4-8",
                                    "cli_session_ids_keys": [],
                                    "system_prompt_tool_names": [
                                        "read",
                                        "persona_memory_recall",
                                        "persona_mental_model_read",
                                        "persona_proposal_submit",
                                    ],
                                    "system_prompt_sandbox": {"mode": "off", "sandboxed": False},
                                    "count": 2,
                                }
                            ],
                        },
                        "consult-abc123-persona-active-1": {
                            "total_sessions": 1,
                            "distinct_runtime_observations": [
                                {
                                    "model_provider": "anthropic",
                                    "model": "claude-opus-4-8",
                                    "cli_session_ids_keys": [],
                                    "system_prompt_tool_names": [],
                                    "system_prompt_sandbox": {"mode": "off", "sandboxed": False},
                                    "count": 1,
                                }
                            ],
                        },
                        "main": {
                            "total_sessions": 1,
                            "distinct_runtime_observations": [
                                {
                                    "model_provider": "anthropic",
                                    "model": "claude-opus-4-8",
                                    "cli_session_ids_keys": [],
                                    "system_prompt_tool_names": ["read", "agents_list", "sessions_spawn", "sessions_yield", "subagents"],
                                    "system_prompt_sandbox": {"mode": "off", "sandboxed": False},
                                    "count": 1,
                                }
                            ],
                        },
                    },
                    "upstream_dist_capabilities": {
                        "embedded_tool_search_modes": ["code", "tools", "directory"],
                        "embedded_tool_search_tool_ids": ["tool_search_code", "tool_search", "tool_describe", "tool_call"],
                        "codex_dynamic_tool_namespace": "openclaw",
                        "codex_always_direct_dynamic_tools": ["agents_list", "sessions_spawn", "sessions_yield"],
                        "subagent_tools_present_in_dist": ["agents_list", "sessions_spawn", "sessions_yield", "subagents"],
                    },
                },
                "adapter_probe": {
                    "status": "verified",
                    "python_version": "Python 3.12.16",
                    "openclaw_cli_version": "OpenClaw 2026.7.1",
                    "openclaw_isolated_node_version": "v24.16.0",
                    "system_node_version": "v20.19.2",
                    "codex_cli_version": "codex-cli 0.136.0",
                    "claude_cli_version": "2.1.161 (Claude Code)",
                    "allowlisted_flags": {
                        "PERSONA_TOOL_BROKER_ENABLED": "true",
                        "persona_tool_broker_token_present": True,
                        "OPENCLAW_PAPER_ADAPTER_ENABLED": "false",
                        "OPENCLAW_LIVE_ADAPTER_ENABLED": "false",
                        "OPENCLAW_CANARY_ADAPTER_ENABLED": "false",
                        "OPENCLAW_PRODUCTION_BROKER_ENABLED": "false",
                        "OPENCLAW_CAPITAL_BINDING_ENABLED": "false",
                    },
                    "http_capabilities": {"status": "ok", "body": {"upstream": {"capabilities_status": "not_exposed"}}},
                    "broker_sqlite_summary": {
                        "db_exists": True,
                        "runs_by_purpose": [{"purpose": "panel_interpretation", "count": 7}],
                        "calls_by_purpose_tool_outcome": [],
                    },
                },
            },
        },
    }


class ProbeOpenClawP0ATest(unittest.TestCase):
    def test_valid_payload_produces_complete_four_purpose_observations_and_detects_legacy_drift(self) -> None:
        report = probe.analyze_raw_probe(_sample_raw_payload())
        self.assertEqual(probe.validate_report_contract(report), [])
        self.assertEqual(report["probe_status"], "ok")
        self.assertTrue(report["pin_comparison"]["checks"]["gateway_matches_upstream_tag"])
        self.assertTrue(report["pin_comparison"]["checks"]["gateway_matches_upstream_commit"])
        self.assertTrue(report["pin_comparison"]["checks"]["gateway_adapter_openclaw_version_match"])
        self.assertTrue(report["pin_comparison"]["checks"]["execution_gates_fail_closed"])
        self.assertEqual(report["legacy_drifted_persona_agents"], ["persona-legacy-drift"])

        by_purpose = {obs["purpose"]: obs for obs in report["observations"]}
        self.assertEqual(by_purpose["daily_cycle"]["status"], "verified")
        self.assertEqual(by_purpose["panel_interpretation"]["status"], "verified")
        self.assertEqual(by_purpose["panel_interpretation"]["tool_id"], "persona_memory_recall")
        self.assertEqual(by_purpose["consultation"]["status"], "verified")
        self.assertEqual(by_purpose["consultation"]["tool_id"], "")
        self.assertTrue(by_purpose["consultation"]["details"]["verified_empty_proven"])
        self.assertEqual(by_purpose["research_child"]["status"], "unavailable")
        self.assertEqual(by_purpose["research_child"]["agent_id"], "pending-p0-c")

    def test_v04_interrupted_gateway_probe_reports_unknown_never_verified_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "raw.json"
            out = Path(tmp) / "fault.json"
            fixture.write_text(json.dumps(_sample_raw_payload()), encoding="utf-8")
            rc = probe.main(["--fixture-json", str(fixture), "--inject-fault", "gateway_probe", "--json-out", str(out)])
            self.assertEqual(rc, 1)
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(probe.validate_report_contract(report), [])
            self.assertEqual(report["probe_status"], "degraded_probe_failed")
            for obs in report["observations"]:
                self.assertEqual(obs["status"], "unknown")
                self.assertEqual(obs["tool_id"], "unknown")
                self.assertEqual(obs["spawn_result"], "probe_failed")

    def test_interrupted_adapter_probe_marks_panel_interpretation_unknown(self) -> None:
        raw = _sample_raw_payload()
        raw["remote"]["body"]["adapter_probe"] = {"status": "probe_failed", "error": "injected_fault:adapter_probe"}
        report = probe.analyze_raw_probe(raw)
        self.assertEqual(probe.validate_report_contract(report), [])
        self.assertEqual(report["probe_status"], "degraded_probe_failed")
        panel = [obs for obs in report["observations"] if obs["purpose"] == "panel_interpretation"][0]
        self.assertEqual(panel["status"], "unknown")
        self.assertEqual(panel["tool_id"], "unknown")

    def test_redaction_guard_rejects_secret_key_and_secret_value(self) -> None:
        with self.assertRaises(probe.RedactionViolationError):
            probe.assert_redacted({"gateway": {"api_key": "harmless"}})
        with self.assertRaises(probe.RedactionViolationError):
            probe.assert_redacted({"note": "leaked sk-live1234567890abcdef"})
        with self.assertRaises(probe.RedactionViolationError):
            probe.assert_redacted({"note": "Authorization: Bearer abcdef1234567890"})
        # Allowlisted safe boolean presence key must pass
        probe.assert_redacted({"persona_tool_broker_token_present": True, "auth_mode": "strict"})

    def test_summary_out_references_full_report_by_sha256_digest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "raw.json"
            full_out = Path(tmp) / "full.json"
            sum_out = Path(tmp) / "summary.json"
            fixture.write_text(json.dumps(_sample_raw_payload()), encoding="utf-8")
            rc = probe.main(["--fixture-json", str(fixture), "--json-out", str(full_out), "--summary-out", str(sum_out)])
            self.assertEqual(rc, 0)
            full_bytes = full_out.read_bytes()
            summary = json.loads(sum_out.read_text(encoding="utf-8"))
            self.assertEqual(summary["full_report_digest"]["sha256"], hashlib.sha256(full_bytes).hexdigest())
            self.assertEqual(summary["full_report_digest"]["bytes"], len(full_bytes))
            purposes = {row["purpose"] for row in summary["observation_groups"]}
            self.assertTrue({"daily_cycle", "panel_interpretation", "consultation", "research_child"}.issubset(purposes))
            self.assertLessEqual(len(sum_out.read_text(encoding="utf-8").splitlines()), 400)


if __name__ == "__main__":
    unittest.main()
