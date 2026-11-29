"""Contract: every dev root-profile compose service has an env-overridable mem_limit."""
import json
import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "docs/deployment/evidence/DEV-COMPOSE-MEMORY-LIMITS-PEAK-SIZED-20261117/evidence.json"
PATTERN = re.compile(r"^\$\{([A-Z0-9_]+):-(\d+)([mg])\}$")
REGISTRY_EVIDENCE = ROOT / "docs/deployment/evidence/REGISTRY-MEMORY-LIMIT-PEAK-SIZED-20261125/evidence.json"
SEARCH_EVIDENCE = ROOT / "docs/deployment/evidence/TEMPLATE-SEARCH-HOSTED-REFUSALS-20261129/evidence.json"
HOST_MIB = 32086


def _mib(value: str) -> int:
    m = PATTERN.match(value)
    assert m, value
    return int(m.group(2)) * (1024 if m.group(3) == "g" else 1)


class ComposeMemoryLimits(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
        cls.root = {
            n: s
            for n, s in compose["services"].items()
            if "root" in (s.get("profiles") or [])
        }
        cls.evidence = json.loads(EVIDENCE.read_text())
        # Preserve the historic snapshot; this task's measurement supersedes only research.
        cls.search_evidence = json.loads(SEARCH_EVIDENCE.read_text())
        budget = cls.search_evidence["limit"]
        research = next(r for r in cls.evidence["services"] if r["service"] == "research-orchestrator-svc")
        cls.evidence["sum_limits_mib"] += budget["limit_mib"] - research["limit_mib"]
        research.update(limit_mib=budget["limit_mib"],
                        peak_mib=cls.search_evidence["measurement"]["peak_rss_bytes"] / 1024**2)

    def test_every_root_service_has_env_overridable_limit(self):
        missing = [n for n, s in self.root.items() if not PATTERN.match(str(s.get("mem_limit", "")))]
        self.assertEqual(missing, [], "root services without ${VAR:-default} mem_limit")

    def test_limits_match_evidence_and_peak_rule(self):
        ev = {r["service"]: r for r in self.evidence["services"]}
        self.assertEqual(set(ev), set(self.root))
        exceptions = self.evidence["floor_exceptions"]
        ratio = self.evidence["min_ratio"]
        self.assertEqual(ratio, 1.5)
        for name, svc in self.root.items():
            limit = _mib(svc["mem_limit"])
            self.assertEqual(limit, ev[name]["limit_mib"], name)
            self.assertGreaterEqual(limit, 128, name)
            peak = ev[name].get("peak_mib")
            if peak is None:
                self.assertTrue(ev[name].get("not_measured_reason"), f"{name}: no peak and no reason")
            elif name not in exceptions:
                self.assertGreaterEqual(limit, ratio * peak, name)
        for name, reason in exceptions.items():
            self.assertIn(name, self.root)
            self.assertTrue(reason)

    def test_minimum_limits_from_incident(self):
        floors = {
            "openclaw-gateway-adapter": 3072, "postgres": 8192,
            "paper-fleet-reconciler": 1280, "alpha-replication-worker": 512,
            "hindsight": 8192, "persona": 512, "postmortems": 512,
        }
        for name, floor in floors.items():
            self.assertGreaterEqual(_mib(self.root[name]["mem_limit"]), floor, name)

    def test_registry_limit_covers_measured_concurrent_peak(self):
        # A reduction needs a new measurement: the limit is checked against the
        # recorded peak of eight concurrent strategy summary pages.
        ev = json.loads(REGISTRY_EVIDENCE.read_text())
        limit = _mib(self.root["registry"]["mem_limit"])
        peak = ev["measurement"]["legitimate_peak_mib"]
        self.assertEqual(peak, ev["limit"]["measured_legitimate_peak_mib"])
        self.assertGreaterEqual(peak, max(ev["measurement"]["results_mib"]["summary_page_x8_runs"]))
        self.assertGreaterEqual(limit, ev["limit"]["min_ratio"] * peak)
        self.assertEqual(ev["limit"]["min_ratio"], 1.5)
        self.assertEqual(limit, ev["limit"]["limit_mib"])

    def test_research_limit_covers_hosted_shape_evaluation_and_guard(self):
        from services.research.template_demand_search import (
            DEFAULT_MEMORY_LIMIT_BYTES, EVALUATION_MEMORY_INCREMENT_BYTES,
        )
        ev = self.search_evidence
        measurement, budget = ev["measurement"], ev["limit"]
        self.assertEqual(measurement["exit_code"], 0)
        self.assertEqual(measurement["status"], "completed")
        self.assertEqual(measurement["symbols"], 60)
        self.assertEqual(measurement["days"], 485)
        self.assertEqual(measurement["backend"], "vectorbt_portfolio")
        self.assertGreater(measurement["evaluation_seconds"], 0)
        self.assertEqual(measurement["source_symbols"], 1950)
        baseline, peak = measurement["post_load_rss_bytes"], measurement["peak_rss_bytes"]
        self.assertGreater(baseline, 0)
        self.assertGreaterEqual(peak, baseline)
        self.assertGreaterEqual(EVALUATION_MEMORY_INCREMENT_BYTES, peak - baseline)
        cap = _mib(self.root["research-orchestrator-svc"]["mem_limit"]) * 1024**2
        self.assertEqual(cap, budget["limit_mib"] * 1024**2)
        self.assertEqual(cap, DEFAULT_MEMORY_LIMIT_BYTES)
        self.assertEqual(budget["guard_increment_bytes"], EVALUATION_MEMORY_INCREMENT_BYTES)
        self.assertGreaterEqual(cap * 9, (peak + EVALUATION_MEMORY_INCREMENT_BYTES) * 10)
        projected = max(peak, budget["hosted_post_load_rss_bytes"] + peak - baseline)
        self.assertEqual(budget["projected_hosted_peak_bytes"], projected)
        self.assertGreaterEqual(cap * 9, (projected + EVALUATION_MEMORY_INCREMENT_BYTES) * 10)
        self.assertEqual(budget["added_mib"], budget["limit_mib"] - 384)
        self.assertLess(budget["added_mib"], budget["hosted_available_mib"])
        doc = (ROOT / "docs/deployment/dev-container-memory-budget.md").read_text()
        self.assertIn(f'{budget["limit_mib"]}m', doc)
        self.assertIn(str(budget["added_mib"]), doc)

    def test_search_svc_above_measured_peak(self):
        self.assertGreater(_mib(self.root["search-svc"]["mem_limit"]), int(11.5 * 1024))

    def test_overcommit_is_documented(self):
        total = sum(_mib(s["mem_limit"]) for s in self.root.values())
        self.assertEqual(total, self.evidence["sum_limits_mib"])
        doc = (ROOT / "docs/deployment/dev-container-memory-budget.md").read_text()
        self.assertIn(f"{total / HOST_MIB:.2f}x", doc)
        self.assertIn("memory.peak", doc)
        self.assertIn("no concurrency cap", doc)

    def test_staging_production_untouched(self):
        for f in ROOT.glob("docker-compose.*.yml"):
            if re.search(r"stag|prod", f.name):
                self.assertNotIn("DEV_MEM_LIMIT_", f.read_text())


if __name__ == "__main__":
    unittest.main()
