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
REPLAY_EVIDENCE = ROOT / "docs/deployment/evidence/TEMPLATE-SEARCH-SCREEN-REPLAY-LINEAR-20261202/evidence.json"
OPENCLAW_GATEWAY_EVIDENCE = ROOT / "docs/deployment/evidence/DEV-FIX-0C8804CE2FFDCE85/evidence.json"
PERSONA_EVIDENCE = ROOT / "docs/deployment/evidence/PERSONA-MEMORY-LIMIT-PEAK-SIZED-20261230/evidence.json"
HOST_MIB = 32086


class _ComposeLoader(yaml.SafeLoader):
    """SafeLoader that tolerates compose merge tags such as !override."""


def _passthrough_tag(loader: yaml.Loader, suffix: str, node: yaml.Node) -> object:
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    return loader.construct_scalar(node)


_ComposeLoader.add_multi_constructor("!", _passthrough_tag)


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
        # Preserve historic snapshots (#8063 and 2026-11-17); replay sizing supersedes only research.
        cls.search_evidence = json.loads(SEARCH_EVIDENCE.read_text())
        cls.replay_evidence = json.loads(REPLAY_EVIDENCE.read_text())
        budget = cls.replay_evidence["limit"]
        research = next(r for r in cls.evidence["services"] if r["service"] == "research-orchestrator-svc")
        cls.evidence["sum_limits_mib"] += budget["limit_mib"] - research["limit_mib"]
        research.update(limit_mib=budget["limit_mib"],
                        peak_mib=budget["measured_eval2_peak_rss_bytes"] / 1024**2)
        cls.openclaw_gateway_evidence = json.loads(OPENCLAW_GATEWAY_EVIDENCE.read_text())
        gw_budget = cls.openclaw_gateway_evidence["limit"]
        gateway = next(r for r in cls.evidence["services"] if r["service"] == "openclaw-gateway")
        cls.evidence["sum_limits_mib"] += gw_budget["limit_mib"] - gateway["limit_mib"]
        gateway.update(
            limit=gw_budget["limit"],
            limit_mib=gw_budget["limit_mib"],
            peak_mib=gw_budget["measured_post_pr9317_max_peak_bytes"] / 1024**2,
        )
        cls.persona_evidence = json.loads(PERSONA_EVIDENCE.read_text())
        persona_budget = cls.persona_evidence["limit"]
        persona = next(r for r in cls.evidence["services"] if r["service"] == "persona")
        cls.evidence["sum_limits_mib"] += persona_budget["limit_mib"] - persona["limit_mib"]
        persona.update(
            limit=persona_budget["limit"],
            limit_mib=persona_budget["limit_mib"],
            peak_mib=persona_budget["recorded_capped_peak_bytes"] / 1024**2,
        )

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
            "openclaw-gateway": 2048,
            "openclaw-gateway-adapter": 3072, "postgres": 8192,
            "paper-fleet-reconciler": 1280, "alpha-replication-worker": 1024,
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
        # 1. Preserve the archived #8063 receipt checks verbatim (historical 60x485 single-backtest baseline).
        hist = self.search_evidence
        h_meas, h_budget = hist["measurement"], hist["limit"]
        self.assertEqual(h_meas["exit_code"], 0)
        self.assertEqual(h_meas["status"], "completed")
        self.assertEqual(h_meas["symbols"], 60)
        self.assertEqual(h_meas["days"], 485)
        self.assertEqual(h_meas["backend"], "vectorbt_portfolio")
        self.assertGreater(h_meas["evaluation_seconds"], 0)
        self.assertEqual(h_meas["source_symbols"], 1950)
        h_base, h_peak = h_meas["post_load_rss_bytes"], h_meas["peak_rss_bytes"]
        self.assertGreater(h_base, 0)
        self.assertGreaterEqual(h_peak, h_base)
        self.assertGreaterEqual(EVALUATION_MEMORY_INCREMENT_BYTES, h_peak - h_base)
        h_cap = h_budget["limit_mib"] * 1024**2
        self.assertEqual(h_cap, 1024 * 1024**2)
        h_proj = max(h_peak, h_budget["hosted_post_load_rss_bytes"] + h_peak - h_base)
        self.assertEqual(h_budget["projected_hosted_peak_bytes"], h_proj)
        self.assertGreaterEqual(h_cap * 9, (h_proj + h_budget["guard_increment_bytes"]) * 10)
        self.assertEqual(h_budget["added_mib"], h_budget["limit_mib"] - 384)
        self.assertLess(h_budget["added_mib"], h_budget["hosted_available_mib"])

        # 2. Conservative non-Dev fallback and staging pin stay at the archived 1024m cap.
        staging = yaml.load((ROOT / "docker-compose.staging-full.yml").read_text(), Loader=_ComposeLoader)
        staging_research = staging["services"]["research-orchestrator-svc"]
        self.assertEqual(staging_research["mem_limit"], f'{h_budget["limit_mib"]}m')
        self.assertEqual(DEFAULT_MEMORY_LIMIT_BYTES, h_cap)

        # 3. Current Dev 1536m sizing and 448 MiB cold-service guard reserve (two consecutive service-mode evals).
        ev = self.replay_evidence
        budget = ev["limit"]
        run = ev["measurement"]["consecutive_two_evaluations_same_process_dec03"]["runs"]["service_1536mib_dev_cap"]
        eval1, eval2 = run["eval_1"], run["eval_2"]
        for item in (eval1, eval2):
            self.assertTrue(item["guard_admitted"])
            self.assertEqual(item["screened_protocol_status"], "completed")
            self.assertGreater(item["runtime_seconds"], 0)
        baseline = run["idle_loaded_rss_bytes"]
        eval1_peak, eval2_peak = eval1["peak_rss_bytes"], eval2["peak_rss_bytes"]
        self.assertEqual(baseline, budget["measured_idle_rss_bytes"])
        self.assertEqual(eval1_peak, budget["measured_eval1_peak_rss_bytes"])
        self.assertEqual(eval2_peak, budget["measured_eval2_peak_rss_bytes"])
        self.assertGreater(baseline, 0)
        self.assertGreaterEqual(eval1_peak, baseline)
        self.assertGreaterEqual(eval2_peak, eval1_peak)
        self.assertEqual(budget["guard_increment_bytes"], EVALUATION_MEMORY_INCREMENT_BYTES)
        self.assertGreaterEqual(EVALUATION_MEMORY_INCREMENT_BYTES, eval1_peak - baseline)
        self.assertGreaterEqual(EVALUATION_MEMORY_INCREMENT_BYTES, eval2_peak - baseline)
        self.assertGreaterEqual(
            EVALUATION_MEMORY_INCREMENT_BYTES,
            budget["projected_60x520_cold_screened_plus_control_increment_bytes"],
        )
        cap = _mib(self.root["research-orchestrator-svc"]["mem_limit"]) * 1024**2
        self.assertEqual(cap, budget["limit_mib"] * 1024**2)
        self.assertEqual(cap, run["configured_limit_bytes"])
        self.assertLessEqual(DEFAULT_MEMORY_LIMIT_BYTES, cap)
        self.assertGreaterEqual(cap, int(1.5 * eval2_peak))
        self.assertGreaterEqual(cap * 9, (eval2_peak + EVALUATION_MEMORY_INCREMENT_BYTES) * 10)
        proj_58x487 = max(eval2_peak, budget["hosted_post_load_rss_bytes"] + eval2_peak - baseline)
        proj_60x501 = proj_58x487 + budget["ols_delta_58x487_to_60x501_bytes"]
        proj_60x520 = proj_58x487 + budget["ols_delta_58x487_to_60x520_bytes"]
        self.assertEqual(budget["projected_hosted_peak_bytes"], proj_58x487)
        self.assertEqual(budget["projected_hosted_60x501_peak_bytes"], proj_60x501)
        self.assertEqual(budget["projected_hosted_60x520_peak_bytes"], proj_60x520)
        self.assertGreaterEqual(cap * 9, (proj_58x487 + EVALUATION_MEMORY_INCREMENT_BYTES) * 10)
        self.assertGreaterEqual(cap * 9, (proj_60x501 + EVALUATION_MEMORY_INCREMENT_BYTES) * 10)
        self.assertGreaterEqual(cap * 9, (proj_60x520 + EVALUATION_MEMORY_INCREMENT_BYTES) * 10)
        self.assertGreaterEqual(cap, int(1.5 * proj_60x520))
        self.assertEqual(budget["old_limit_mib"], h_budget["limit_mib"])
        self.assertEqual(budget["added_mib"], budget["limit_mib"] - budget["old_limit_mib"])
        self.assertEqual(budget["added_over_384_mib"], budget["limit_mib"] - 384)
        self.assertLess(budget["added_mib"], budget["hosted_available_mib"])
        self.assertLess(budget["added_over_384_mib"], budget["hosted_available_mib"])
        doc = (ROOT / "docs/deployment/dev-container-memory-budget.md").read_text()
        self.assertIn(f'{budget["limit_mib"]}m', doc)
        self.assertIn(str(budget["added_mib"]), doc)
        self.assertIn(f'{h_budget["limit_mib"]}m', doc)
        self.assertIn(str(h_budget["added_mib"]), doc)

    def test_openclaw_gateway_limit_covers_post_pr9317_peak(self):
        gw_budget = self.openclaw_gateway_evidence["limit"]
        measurements = self.openclaw_gateway_evidence["hosted_storage_budget_measurements"]
        post_pr9317_peaks = [
            m["peak_bytes"]
            for m in measurements
            if m.get("relation_to_pr_9317") == "after"
        ]
        self.assertTrue(post_pr9317_peaks)
        max_peak = max(post_pr9317_peaks)
        self.assertEqual(max_peak, gw_budget["measured_post_pr9317_max_peak_bytes"])
        self.assertEqual(gw_budget["min_ratio"], 1.5)
        old_cap = gw_budget["old_limit_mib"] * 1024**2
        self.assertLess(old_cap, int(gw_budget["min_ratio"] * max_peak))
        cap = _mib(self.root["openclaw-gateway"]["mem_limit"]) * 1024**2
        self.assertEqual(cap, gw_budget["limit_mib"] * 1024**2)
        self.assertGreaterEqual(cap, int(gw_budget["min_ratio"] * max_peak))
        self.assertEqual(gw_budget["added_mib"], gw_budget["limit_mib"] - gw_budget["old_limit_mib"])
        self.assertLess(gw_budget["added_mib"], gw_budget["hosted_available_mib"])
        doc = (ROOT / "docs/deployment/dev-container-memory-budget.md").read_text()
        self.assertIn("DEV-FIX-0C8804CE2FFDCE85", doc)
        self.assertIn("DEV_MEM_LIMIT_OPENCLAW_GATEWAY", doc)
        self.assertIn("2g", doc)

    def test_persona_limit_covers_recorded_capped_peak(self):
        budget = self.persona_evidence["limit"]
        # OOM-killed at 512 MiB on 2026-12-30: the recorded peak is the old limit, a lower bound only.
        peak = budget["recorded_capped_peak_bytes"]
        self.assertGreaterEqual(peak, self.persona_evidence["hosted_facts"]["cgroup_anon_at_kill_bytes"])
        self.assertGreaterEqual(peak, self.persona_evidence["hosted_facts"]["start_up_peak_bytes"])
        self.assertEqual(budget["min_ratio"], 1.5)
        cap = _mib(self.root["persona"]["mem_limit"]) * 1024**2
        self.assertGreaterEqual(cap, budget["min_ratio"] * peak)
        self.assertEqual(cap, budget["limit_mib"] * 1024**2)
        doc = (ROOT / "docs/deployment/dev-container-memory-budget.md").read_text()
        self.assertIn("PERSONA-MEMORY-LIMIT-PEAK-SIZED-20261230", doc)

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
