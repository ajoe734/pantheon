"""PERSONA-TOOL-R1-MCP-RUNTIME-AND-PROBES-20261208 AC1: compose wiring contract for the P2 MCP runtime."""
from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
FLAGS = (
    "PERSONA_MARKET_DATA_MCP_ENABLED",
    "PERSONA_MARKET_DATA_OWNER_APPROVED",
    "PERSONA_RESEARCH_BACKTEST_ENABLED",
    "PERSONA_QUANTLIB_PRICING_ENABLED",
    "PERSONA_RESEARCH_AUTHORITY_OWNER_APPROVED",
)


class _Loader(yaml.SafeLoader):
    pass


_Loader.add_multi_constructor("!", lambda loader, suffix, node: loader.construct_scalar(node))


class PersonaToolMcpRuntimeCompose(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.services = yaml.load((ROOT / "docker-compose.yml").read_text(), Loader=_Loader)["services"]

    def test_activation_flags_default_off_on_adapter_and_gateway(self):
        for name in ("openclaw-gateway-adapter", "openclaw-gateway"):
            env = self.services[name]["environment"]
            for flag in FLAGS:
                self.assertRegex(str(env[flag]), r":-false\}$", f"{name}:{flag} must default off")
        adapter = self.services["openclaw-gateway-adapter"]["environment"]
        self.assertRegex(str(adapter["PANTHEON_PERSONA_MCP_REGISTRATION_ENABLED"]), r":-false\}$")
        self.assertRegex(str(adapter["PERSONA_RESEARCH_WORKER_MCP_ENABLED"]), r":-false\}$")

    def test_adapter_routes_compute_and_parquet_to_dependency_bearing_containers(self):
        env = self.services["openclaw-gateway-adapter"]["environment"]
        self.assertEqual(env["PERSONA_TOOL_BROKER_MARKET_DATA_SERVICE_URL"], "http://research-orchestrator-svc:8101")
        self.assertEqual(env["PERSONA_TOOL_BROKER_RESEARCH_ORCHESTRATOR_URL"], "http://research-orchestrator-svc:8101")
        self.assertEqual(env["PERSONA_TOOL_BROKER_RESEARCH_WORKER_GATEWAY_URL"],
                         "http://research-worker-gateway-compute-svc:8103")
        # vectorbt/QuantLib run in the research image over authenticated HTTP, never in the adapter.
        self.assertEqual(env["PERSONA_TOOL_BROKER_RESEARCH_COMPUTE_SERVICE_URL"], "http://research-orchestrator-svc:8101")
        self.assertIn("PERSONA_RESEARCH_COMPUTE_SERVICE_TOKEN", env["PERSONA_TOOL_BROKER_RESEARCH_COMPUTE_SERVICE_TOKEN"])
        # The in-process parquet store root must not be configured on the adapter (no pyarrow there).
        self.assertNotIn("PERSONA_TOOL_BROKER_MARKET_DATA_STORE_ROOT", env)
        self.assertNotIn("GOVERNED_MARKET_STORE_ROOT", env)
        orch = self.services["research-orchestrator-svc"]
        self.assertIn("PERSONA_MARKET_DATA_SERVICE_TOKEN", orch["environment"])
        self.assertIn("PERSONA_RESEARCH_COMPUTE_SERVICE_TOKEN", orch["environment"])
        self.assertIn("GOVERNED_MARKET_STORE_ROOT", orch["environment"])
        # persona-research-authority-readback needs the tenant; without it the probe skips forever.
        self.assertIn("PANTHEON_TENANT_ID", orch["environment"])
        self.assertTrue(any(str(v).startswith("source-ingest-data:/data/source-ingest:ro") for v in orch["volumes"]))

    def test_compute_worker_runs_in_research_image_with_bounded_memory(self):
        svc = self.services["research-worker-gateway-compute-svc"]
        self.assertEqual(svc["build"]["dockerfile"], "services/research/Dockerfile")
        self.assertRegex(str(svc["mem_limit"]), r"^\$\{DEV_MEM_LIMIT_[A-Z_]+:-\d+[mg]\}$")
        limit_mib = int(re.search(r":-(\d+)([mg])\}", svc["mem_limit"]).group(1)) * (
            1024 if svc["mem_limit"].endswith("g}") else 1)
        sandbox_mib = int(re.search(r":-(\d+)\}", svc["environment"]["RESEARCH_WORKER_GATEWAY_SANDBOX_MEMORY_MB"]).group(1))
        jobs = int(re.search(r":-(\d+)\}", svc["environment"]["RESEARCH_WORKER_GATEWAY_MAX_ACTIVE_JOBS"]).group(1))
        self.assertGreaterEqual(jobs, 1)
        # Worst case: every active job reaches its sandbox ceiling at once; that must still fit under mem_limit.
        self.assertEqual(limit_mib, 1536)
        self.assertLess(jobs * sandbox_mib, limit_mib)
        self.assertIn("root", svc["profiles"])
        self.assertIn("research", svc["profiles"])
        self.assertRegex(str(svc["environment"]["RESEARCH_WORKER_GATEWAY_STATSMODELS_MCP_ENABLED"]), r":-false\}$")
        # The stock gateway image has no statsmodels lock: the broker must not point at it.
        stock = self.services["research-worker-gateway-svc"]
        self.assertEqual(stock["build"]["dockerfile"], "services/research-worker-gateway/Dockerfile")


if __name__ == "__main__":
    unittest.main()
