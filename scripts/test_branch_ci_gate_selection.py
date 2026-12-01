"""Prove branch-ci's smoke job selects every applicable independent gate.

DTG-CI-01: the workflow must run the tooling core gate, the tooling
integration-authority gate, and the product/mixed gate independently rather
than as a single either/or choice, so a mixed tooling+product diff runs both
tooling gates *and* product smoke instead of skipping one.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml

from scripts import component_boundary

WORKFLOW_PATH = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "branch-ci.yml"

STEP_NAMES = (
    "Run tooling smoke gate",
    "Run tooling integration-authority gate",
    "Run product or mixed smoke gate",
)

WORKFLOW_CONTRACT_STEP_NAME = "Verify workflow contract"
EXPECTED_CONTRACT_TEST_COMMAND = (
    "python3 -m unittest scripts.test_branch_ci_gate_selection scripts.test_ci_worker_sandbox_provision"
)
TENANT_FALLBACK_AUDIT_STEP_NAME = "BFF tenant fallback audit gate"
EXPECTED_TENANT_FALLBACK_AUDIT_COMMAND = (
    "python3 -m pytest -q services/control-plane/bff/tests/test_tenant_fallback_audit.py"
)
EXPECTED_SMOKE_JOB_TIMEOUT_MINUTES = 55
SOURCE_INGESTION_STEP_NAME = "Run source ingestion tests"
MARKET_DATA_BUDGET_STEP_NAME = "Market data budget check"
EXPECTED_MARKET_DATA_BUDGET_COMMANDS = (
    "python3 -m pytest -q scripts/test_check_market_data_budget.py",
    "python3 scripts/check_market_data_budget.py --output /tmp/market-data-budget-report.json",
)
# CI-DOCS-ONLY-PR-SKIP-HEAVY-20261201: the one condition a pinned "unconditional"
# step may carry. It is true on every push and on every pull request the docs-only
# classifier did not answer true for (scripts/test_ci_docs_only_change.py).
DOCS_ONLY_GATE = "steps.docs_only.outputs.docs_only != 'true'"
COMPOSE_CONTRACT_STEP_NAME = "Run compose contract tests"
COMPOSE_CONTRACT_TEST_FILES = (
    "scripts/test_paper_runtime_topology_contract.py",
    "services/evolution/test_compose_activation.py",
    "services/openclaw-gateway-adapter/test_compose_activation.py",
    "services/paper_fleet_reconciler/test_paper_fleet_reconciler.py::TestPaperPerformanceComposeWiring",
    "services/trade_journey/test_lifecycle_projector_compose.py",
    "tests/integration/test_product_functional_compose_contract.py",
)


def _load_workflow() -> dict:
    return yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))


def _load_smoke_step_conditions() -> dict[str, str]:
    workflow = _load_workflow()
    smoke_steps = workflow["jobs"]["smoke"]["steps"]
    conditions = {}
    for step in smoke_steps:
        name = step.get("name")
        if name in STEP_NAMES:
            conditions[name] = step["if"]
    return conditions


def _evaluate_condition(expr: str, outputs: dict[str, bool]) -> bool:
    """Evaluate the subset of GitHub Actions expression syntax this workflow uses."""
    py_expr = expr.replace("steps.docs_only.outputs.docs_only", repr(""))  # not docs-only
    for key, value in outputs.items():
        token = f"steps.boundary.outputs.{key}"
        py_expr = py_expr.replace(token, repr(str(value).lower()))
    py_expr = py_expr.replace("||", " or ").replace("&&", " and ")
    if re.search(r"steps\.boundary\.outputs\.\w+", py_expr):
        raise AssertionError(f"unresolved output token in: {py_expr}")
    return bool(eval(py_expr))  # noqa: S307 - controlled input from our own workflow file


class BranchCiGateSelectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.manifest = component_boundary.load_manifest()
        cls.workflow = _load_workflow()
        cls.smoke_job = cls.workflow["jobs"]["smoke"]
        cls.smoke_steps = cls.smoke_job["steps"]
        cls.conditions = _load_smoke_step_conditions()

    def test_smoke_job_timeout_minutes_is_55(self) -> None:
        self.assertEqual(
            self.smoke_job.get("timeout-minutes"),
            EXPECTED_SMOKE_JOB_TIMEOUT_MINUTES,
        )
        self.assertNotIn("continue-on-error", self.smoke_job)

    def test_workflow_contract_step_present_and_unconditional(self) -> None:
        contract_step = next(
            (s for s in self.smoke_steps if s.get("name") == WORKFLOW_CONTRACT_STEP_NAME),
            None,
        )
        self.assertIsNotNone(
            contract_step,
            f"Step {WORKFLOW_CONTRACT_STEP_NAME!r} not found in smoke job steps",
        )
        self.assertIn(
            contract_step.get("if"),
            (None, DOCS_ONLY_GATE),
            f"Step {WORKFLOW_CONTRACT_STEP_NAME!r} must execute unconditionally without 'if'",
        )
        self.assertFalse(
            contract_step.get("continue-on-error", False),
            f"Step {WORKFLOW_CONTRACT_STEP_NAME!r} must not have continue-on-error",
        )

    def test_workflow_contract_step_exact_command(self) -> None:
        contract_step = next(
            (s for s in self.smoke_steps if s.get("name") == WORKFLOW_CONTRACT_STEP_NAME),
            None,
        )
        self.assertIsNotNone(
            contract_step,
            f"Step {WORKFLOW_CONTRACT_STEP_NAME!r} not found in smoke job steps",
        )
        command = contract_step.get("run", "").strip()
        self.assertEqual(command, EXPECTED_CONTRACT_TEST_COMMAND)

    def test_workflow_contract_step_placed_after_dependency_installation(self) -> None:
        names = [s.get("name") for s in self.smoke_steps]
        self.assertIn("Install test dependencies", names)
        self.assertIn(WORKFLOW_CONTRACT_STEP_NAME, names)
        deps_index = names.index("Install test dependencies")
        contract_index = names.index(WORKFLOW_CONTRACT_STEP_NAME)
        self.assertGreater(contract_index, deps_index)

    def test_tenant_fallback_audit_step_pinned(self) -> None:
        names = [s.get("name") for s in self.smoke_steps]
        self.assertIn(TENANT_FALLBACK_AUDIT_STEP_NAME, names)
        step = self.smoke_steps[names.index(TENANT_FALLBACK_AUDIT_STEP_NAME)]
        self.assertIn(step.get("if"), (None, DOCS_ONLY_GATE), "BFF tenant fallback audit gate must run unconditionally")
        self.assertFalse(step.get("continue-on-error", False))
        self.assertGreater(
            names.index(TENANT_FALLBACK_AUDIT_STEP_NAME),
            names.index("Install test dependencies"),
        )
        command = step.get("run", "").strip()
        self.assertEqual(command, EXPECTED_TENANT_FALLBACK_AUDIT_COMMAND)
        pytest_args = command.split("python3 -m pytest", 1)[1]
        for flag in ("--deselect", "--ignore", " -k ", " -m ", "--lf"):
            self.assertNotIn(flag, pytest_args)

    def test_market_data_budget_step_pinned(self) -> None:
        names = [s.get("name") for s in self.smoke_steps]
        self.assertIn(MARKET_DATA_BUDGET_STEP_NAME, names)
        index = names.index(MARKET_DATA_BUDGET_STEP_NAME)
        step = self.smoke_steps[index]
        self.assertIn(step.get("if"), (None, DOCS_ONLY_GATE), "market data budget check must run unconditionally")
        self.assertFalse(step.get("continue-on-error", False))
        self.assertLessEqual(step.get("timeout-minutes", 0), 5)
        self.assertGreater(step.get("timeout-minutes", 0), 0)
        # pyarrow comes from the source ingestion requirements, so the step must run after them
        self.assertGreater(index, names.index("Install source ingestion dependencies"))
        commands = tuple(line.strip() for line in step["run"].strip().splitlines())
        self.assertEqual(commands, EXPECTED_MARKET_DATA_BUDGET_COMMANDS)
        for flag in ("|| true", "--only", "--deselect", "-k "):
            self.assertNotIn(flag, step["run"])

    def test_source_ingestion_step_pinned(self) -> None:
        names = [s.get("name") for s in self.smoke_steps]
        self.assertIn(SOURCE_INGESTION_STEP_NAME, names)
        step = self.smoke_steps[names.index(SOURCE_INGESTION_STEP_NAME)]
        self.assertIn(step.get("if"), (None, DOCS_ONLY_GATE), "source ingestion tests must run unconditionally")
        self.assertFalse(step.get("continue-on-error", False))
        self.assertEqual(step.get("timeout-minutes"), 25)
        self.assertGreater(names.index(SOURCE_INGESTION_STEP_NAME), names.index("Install test dependencies"))
        self.assertGreater(
            names.index(SOURCE_INGESTION_STEP_NAME),
            names.index("Install source ingestion dependencies"),
        )
        run = step.get("run", "")
        # Sharded runner: same targets (defined in the script), per-shard data dirs.
        commands = [ln.strip() for ln in run.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        self.assertEqual(
            commands,
            ["python3 scripts/ci_source_ingestion_test_shards.py --shards 4 --max-test-seconds 300"],
        )
        # Every source ingestion test file must be covered by expand_targets() and land in
        # exactly one non-empty shard; dropping a target, a file path, or a shard must fail.
        from scripts import ci_source_ingestion_test_shards as sharder

        root = sharder.REPO_ROOT
        self.assertEqual(
            tuple(sharder.TARGETS),
            ("services/source_ingestion/tests", "services/source_ingestion/test_*.py"),
        )
        expected_files = sorted(
            str(p.relative_to(root))
            for p in (root / "services/source_ingestion").rglob("test_*.py")
        )
        self.assertTrue(expected_files)

        def expand_covered_files(target_paths: list[str]) -> list[str]:
            covered: set[str] = set()
            for rel in target_paths:
                p = root / rel
                if p.is_dir():
                    covered.update(str(f.relative_to(root)) for f in p.rglob("test_*.py"))
                elif p.is_file() and p.name.startswith("test_") and p.suffix == ".py":
                    covered.add(str(p.relative_to(root)))
            return sorted(covered)

        def assert_pin_coverage(target_paths: list[str], shard_plan: list[list[str]]) -> None:
            covered = expand_covered_files(target_paths)
            self.assertEqual(covered, expected_files, "a source ingestion test path was dropped")
            self.assertEqual(len(shard_plan), 4, "a shard was dropped")
            for shard in shard_plan:
                self.assertTrue(shard, "a shard is empty")
            flat = [f for shard in shard_plan for f in shard]
            self.assertEqual(len(flat), len(set(flat)), "duplicate test path across shards")
            self.assertEqual(sorted(flat), expected_files, "shard plan dropped a test path")

        target_paths = sharder.expand_targets()
        covered_files = expand_covered_files(target_paths)
        plan = sharder.plan_shards(covered_files, 4)
        assert_pin_coverage(target_paths, plan)
        with self.assertRaises(AssertionError):
            assert_pin_coverage(target_paths[:-1], plan)
        with self.assertRaises(AssertionError):
            assert_pin_coverage(target_paths, plan[:-1])
        with self.assertRaises(AssertionError):
            assert_pin_coverage(target_paths, [*plan[:-1], []])
        with self.assertRaises(AssertionError):
            assert_pin_coverage(target_paths, [plan[0][1:], *plan[1:]])
        for weighted in sharder.FILE_WEIGHTS:
            self.assertIn(weighted, expected_files)
        runner = (Path(__file__).resolve().parent / "ci_source_ingestion_test_shards.py").read_text()
        self.assertIn("services/source_ingestion/tests", runner)
        self.assertIn("services/source_ingestion/test_*.py", runner)
        self.assertIn("SOURCE_INGEST_DATA_DIR", runner)
        dsn = step.get("env", {}).get("SOURCE_INGEST_TEST_POSTGRES_DSN", "")
        self.assertTrue(dsn.startswith("postgresql://"))
        self.assertIn("localhost:5432", dsn)
        for flag in ("--deselect", "--ignore", " -k ", " -m ", "--lf"):
            self.assertNotIn(flag, run)
        for flag in ("--deselect", "--ignore", "--lf", "-k", "--co "):
            self.assertNotIn(f'"{flag}"', runner)

    def test_compose_contract_step_pinned(self) -> None:
        names = [s.get("name") for s in self.smoke_steps]
        self.assertIn(COMPOSE_CONTRACT_STEP_NAME, names)
        step = self.smoke_steps[names.index(COMPOSE_CONTRACT_STEP_NAME)]
        self.assertIn(step.get("if"), (None, DOCS_ONLY_GATE), "compose contract tests must run unconditionally")
        self.assertFalse(step.get("continue-on-error", False))
        self.assertGreater(names.index(COMPOSE_CONTRACT_STEP_NAME), names.index("Install test dependencies"))
        run = step.get("run", "")
        for test_file in COMPOSE_CONTRACT_TEST_FILES:
            self.assertIn(test_file, run)
        dsn = step.get("env", {}).get("DATABASE_URL", "")
        self.assertTrue(dsn.startswith("postgresql://"))
        self.assertIn("localhost:5432", dsn)
        pytest_args = run.split("python3 -m pytest", 1)[1]
        for flag in ("--deselect", "--ignore", " -k ", " -m ", "--lf"):
            self.assertNotIn(flag, pytest_args)

    def test_smoke_job_has_healthchecked_postgres_service(self) -> None:
        postgres = self.smoke_job.get("services", {}).get("postgres")
        self.assertIsNotNone(postgres, "smoke job must define a postgres service")
        self.assertIn("--health-cmd", postgres.get("options", ""))
        self.assertIn("5432:5432", [str(p) for p in postgres.get("ports", [])])

    def test_root_requirements_include_psycopg(self) -> None:
        text = (WORKFLOW_PATH.parents[2] / "requirements.txt").read_text(encoding="utf-8")
        self.assertRegex(text, r"(?m)^psycopg\[binary\]")

    def test_existing_step_timeouts_preserved(self) -> None:
        step_by_name = {s.get("name"): s for s in self.smoke_steps if s.get("name")}
        self.assertEqual(
            step_by_name.get("Provision real worker sandbox", {}).get("timeout-minutes"),
            5,
        )
        self.assertEqual(
            step_by_name.get("Verify real worker sandbox boundaries", {}).get("timeout-minutes"),
            3,
        )

    def test_sandbox_provisioning_uses_bounded_helper(self) -> None:
        step = {s.get("name"): s for s in self.smoke_steps if s.get("name")}[
            "Provision real worker sandbox"
        ]
        self.assertEqual(step.get("run", "").strip(), "bash scripts/ci/provision_worker_sandbox.sh")

    def test_all_three_named_steps_present(self) -> None:
        self.assertEqual(set(self.conditions), set(STEP_NAMES))

    def test_mixed_tooling_and_product_diff_selects_both_tooling_gates_and_product_smoke(
        self,
    ) -> None:
        result = component_boundary.classify_paths(
            self.manifest,
            [".orchestrator/supervisor.py", "services/trade_journey/lifecycle_projector.py"],
        )
        for name in STEP_NAMES:
            with self.subTest(step=name):
                self.assertTrue(_evaluate_condition(self.conditions[name], result))

    def test_unknown_only_diff_falls_through_to_product_or_mixed_gate(self) -> None:
        result = component_boundary.classify_paths(self.manifest, ["totally/unknown/path.bin"])
        self.assertFalse(_evaluate_condition(self.conditions["Run tooling smoke gate"], result))
        self.assertFalse(
            _evaluate_condition(self.conditions["Run tooling integration-authority gate"], result)
        )
        self.assertTrue(
            _evaluate_condition(self.conditions["Run product or mixed smoke gate"], result)
        )

    def test_tooling_only_diff_skips_product_gate(self) -> None:
        result = component_boundary.classify_paths(self.manifest, [".orchestrator/supervisor.py"])
        self.assertTrue(_evaluate_condition(self.conditions["Run tooling smoke gate"], result))
        self.assertFalse(
            _evaluate_condition(self.conditions["Run product or mixed smoke gate"], result)
        )


if __name__ == "__main__":
    unittest.main()
