"""PERSONA-TOOL-R1-MCP-RUNTIME-AND-PROBES-20261208 AC1: compose wiring contract for the P2 MCP runtime."""
from __future__ import annotations

import hashlib
import json
import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
MOBY_SECCOMP_V023_DEFAULT_SHA256 = "536529b665dd0972c37bfb569f5d4ac8a53592e7b00752bc39ff063ca9864c74"
CLONE_NEWUSER_AND_NEWNET = 0x50000000  # 1342177280
SECCOMP_PROFILE_REL = "./services/research-worker-gateway/seccomp-compute-sandbox.json"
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
        compose = yaml.load((ROOT / "docker-compose.yml").read_text(), Loader=_Loader)
        cls.services = compose["services"]
        cls.volumes = compose.get("volumes") or {}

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
        self.assertNotIn("security_opt", stock)

    def test_compute_worker_seccomp_profile_is_minimal_traceable_diff_from_moby_default(self):
        svc = self.services["research-worker-gateway-compute-svc"]
        self.assertEqual(svc.get("security_opt"), [f"seccomp={SECCOMP_PROFILE_REL}"])
        self.assertFalse(svc.get("privileged"))
        self.assertNotIn("cap_add", svc)
        for opt in svc.get("security_opt", []):
            self.assertNotIn("unconfined", str(opt).lower())
        # Stock gateway and orchestrator remain untouched by compute worker seccomp override.
        self.assertNotIn("security_opt", self.services["research-worker-gateway-svc"])
        self.assertNotIn("security_opt", self.services["research-orchestrator-svc"])

        profile_path = ROOT / SECCOMP_PROFILE_REL.lstrip("./")
        profile = json.loads(profile_path.read_text(encoding="utf-8"))
        self.assertEqual(set(profile.keys()), {"defaultAction", "defaultErrnoRet", "archMap", "syscalls"})
        self.assertEqual(profile["defaultAction"], "SCMP_ACT_ERRNO")
        self.assertEqual(profile["defaultErrnoRet"], 1)
        self.assertEqual(len(profile["syscalls"]), 34)

        added_rule = profile["syscalls"].pop()
        self.assertEqual(added_rule["names"], ["unshare"])
        self.assertEqual(added_rule["action"], "SCMP_ACT_ALLOW")
        self.assertEqual(
            added_rule["args"],
            [{"index": 0, "value": CLONE_NEWUSER_AND_NEWNET, "op": "SCMP_CMP_EQ"}],
        )
        self.assertNotIn("includes", added_rule)
        self.assertNotIn("excludes", added_rule)
        comment = added_rule.get("comment", "")
        self.assertIn("moby/profiles@seccomp/v0.2.3", comment)
        self.assertIn("Apache-2.0", comment)
        self.assertIn(MOBY_SECCOMP_V023_DEFAULT_SHA256, comment)

        baseline_bytes = json.dumps(profile, indent="\t").encode("utf-8")
        self.assertEqual(
            hashlib.sha256(baseline_bytes).hexdigest(),
            MOBY_SECCOMP_V023_DEFAULT_SHA256,
        )

    def test_compute_worker_mounts_governed_market_store_read_only(self):
        from services.research.governed_market_dataset import DEFAULT_STORE_ROOT

        expected_root = f"${{GOVERNED_MARKET_STORE_ROOT:-{DEFAULT_STORE_ROOT}}}"
        svc = self.services["research-worker-gateway-compute-svc"]
        env = svc["environment"]
        orch_env = self.services["research-orchestrator-svc"]["environment"]
        self.assertEqual(env.get("GOVERNED_MARKET_STORE_ROOT"), expected_root)
        self.assertEqual(orch_env.get("GOVERNED_MARKET_STORE_ROOT"), expected_root)
        expected_mount = {
            "type": "volume",
            "source": "source-ingest-data",
            "target": DEFAULT_STORE_ROOT,
            "read_only": True,
            "volume": {"subpath": "market_data_store"},
        }
        source_mounts = [v for v in svc["volumes"] if "source-ingest-data" in str(v)]
        self.assertEqual(len(source_mounts), 1, f"expected single subpath mount: {source_mounts}")
        self.assertIsInstance(
            source_mounts[0],
            dict,
            f"compute must not mount whole source-ingest-data volume: {source_mounts[0]}",
        )
        self.assertEqual(source_mounts[0], expected_mount)
        self.assertNotIn("source-ingest-data:/data/source-ingest:ro", svc["volumes"])
        self.assertNotIn("source-ingest-data:/data/source-ingest", svc["volumes"])
        self.assertIn("source-ingest-data", self.volumes)
        self.assertNotIn("SOURCE_INGEST_CONTROLLER_TOKEN", env)
        self.assertNotIn("SOURCE_INGEST_CONTROLLER_TOKEN_FILE", env)
        stock = self.services["research-worker-gateway-svc"]
        self.assertNotIn("GOVERNED_MARKET_STORE_ROOT", stock["environment"])
        self.assertFalse(any("source-ingest-data" in str(v) for v in stock["volumes"]))


if __name__ == "__main__":
    unittest.main()
