"""Prove branch-ci's smoke job selects every applicable independent gate.

DTG-CI-01: the workflow must run the tooling core gate, the tooling
integration-authority gate, and the product/mixed gate independently rather
than as a single either/or choice, so a mixed tooling+product diff runs both
tooling gates *and* product smoke instead of skipping one.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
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
    "python3 -m unittest scripts.test_branch_ci_gate_selection scripts.test_ci_worker_sandbox_provision\n"
    "python3 -m pytest -q scripts/test_branch_ci_postgres_images.py"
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

    def test_smoke_database_steps_share_the_same_docs_gate_after_reader_guard(self) -> None:
        self.assertNotIn("services", self.smoke_job)
        self.assertEqual(self.smoke_job["runs-on"], "ubuntu-24.04")
        names = [s.get("name") for s in self.smoke_steps]
        reader = names.index("Build-input reader inventory guard")
        self.assertNotIn("if", self.smoke_steps[reader])
        self.assertTrue(self.smoke_steps[reader]["continue-on-error"])
        self.assertLess(names.index("Classify docs-only change"), reader)
        previous = reader
        for name in ("Start isolated Smoke PostgreSQL", SOURCE_INGESTION_STEP_NAME,
                     COMPOSE_CONTRACT_STEP_NAME, "Stop isolated Smoke PostgreSQL"):
            index = names.index(name)
            self.assertGreater(index, previous)
            previous = index
            step = self.smoke_steps[index]
            self.assertEqual(step["if"], DOCS_ONLY_GATE)
            self.assertNotIn("continue-on-error", step)
        dsn = "postgresql://pantheon:pantheon@localhost:5432/source_ingest_test"
        for name, key in ((SOURCE_INGESTION_STEP_NAME, "SOURCE_INGEST_TEST_POSTGRES_DSN"),
                          (COMPOSE_CONTRACT_STEP_NAME, "DATABASE_URL")):
            self.assertEqual(self.smoke_steps[names.index(name)]["env"][key], dsn)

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

    def test_boundary_step_reads_large_classifications_without_exec_limits(self) -> None:
        step = next(s for s in self.smoke_steps if s.get("id") == "boundary")
        tooling = [f"scripts/git/test_promotion_{i}.py" for i in range(1200)]
        product = [f"services/consultation/tests/test_panel_{i}.py" for i in range(1200)]
        mixed = tooling + product + [".github/workflows/branch-ci.yml"]
        fields = ("tooling_only", "development_tooling_touched", "product_touched", "delivery_touched")
        with tempfile.TemporaryDirectory() as tmp:
            # Replay real classifier output without depending on the checkout's Git history.
            classifier = Path(tmp, "scripts", "component_boundary.py")
            classifier.parent.mkdir()
            classifier.write_text("import sys\nsys.stdout.write(sys.stdin.read())\n", encoding="utf-8")
            output = Path(tmp, "outputs")
            for paths in (tooling, product, mixed):
                with self.subTest(first_path=paths[0], path_count=len(paths)):
                    classification = component_boundary.classify_paths(self.manifest, paths)
                    payload = json.dumps(classification, sort_keys=True)
                    self.assertGreater(len(payload.encode()), 128 * 1024)
                    output.write_text("", encoding="utf-8")
                    result = subprocess.run(
                        ["bash", "-e", "-c", step["run"]],
                        cwd=tmp,
                        env=dict(os.environ, BASE_SHA="", HEAD_SHA="HEAD",
                                 RUNNER_TEMP=tmp, GITHUB_OUTPUT=str(output)),
                        input=payload + "\n",
                        text=True,
                        capture_output=True,
                        timeout=15,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(
                        output.read_text(encoding="utf-8").splitlines(),
                        [f"{field}={str(classification[field]).lower()}" for field in fields],
                    )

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

    def test_dispatch_boundary_classification_matches_pull_request_when_dev_updates_product(
        self,
    ) -> None:
        from scripts import ci_fast_checks as fast

        boundary_step = next(s for s in self.smoke_steps if s.get("id") == "boundary")
        step_env = boundary_step.get("env") or {}
        self.assertEqual(step_env.get("DISPATCH_PR_NUMBER"), "${{ inputs.pr_number || '' }}")
        self.assertEqual(
            step_env.get("PINNED_BASE_SHA"), "${{ needs.prepare-merge.outputs.base_sha || '' }}"
        )
        self.assertEqual(
            step_env.get("EXPECTED_HEAD_SHA"), "${{ inputs.expected_head_sha || '' }}"
        )

        gate_names = (
            "Run tooling smoke gate",
            "Run tooling integration-authority gate",
            "Run delivery diagnostics and exit-status regressions",
            "Run product or mixed smoke gate",
        )
        gate_conditions = {
            s["name"]: s["if"] for s in self.smoke_steps if s.get("name") in gate_names
        }
        self.assertEqual(set(gate_conditions), set(gate_names))

        repo_root = WORKFLOW_PATH.parents[2]
        py_bin_dir = str(Path(sys.executable).parent)

        def _git(cwd: Path, *args: str) -> str:
            proc = subprocess.run(
                ["git", "-C", str(cwd), *args],
                check=True,
                capture_output=True,
                text=True,
            )
            return proc.stdout.strip()

        def _replay_classify(
            cwd: Path,
            output_file: Path,
            *,
            base_sha: str,
            head_sha: str,
            dispatch_pr_number: str = "",
            pinned_base_sha: str = "",
            expected_head_sha: str = "",
        ) -> tuple[subprocess.CompletedProcess[str], dict[str, bool], set[str]]:
            output_file.write_text("", encoding="utf-8")
            env = dict(os.environ)
            env["PATH"] = py_bin_dir + os.pathsep + env.get("PATH", "")
            env.update(
                BASE_SHA=base_sha,
                HEAD_SHA=head_sha,
                DISPATCH_PR_NUMBER=dispatch_pr_number,
                PINNED_BASE_SHA=pinned_base_sha,
                EXPECTED_HEAD_SHA=expected_head_sha,
                GITHUB_OUTPUT=str(output_file),
            )
            proc = subprocess.run(
                ["bash", "-e", "-c", boundary_step["run"]],
                cwd=cwd,
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            outputs: dict[str, bool] = {}
            if proc.returncode == 0:
                for line in output_file.read_text(encoding="utf-8").splitlines():
                    key, val = line.split("=", 1)
                    outputs[key] = val == "true"
            selected = (
                {name for name, expr in gate_conditions.items() if _evaluate_condition(expr, outputs)}
                if outputs
                else set()
            )
            return proc, outputs, selected

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            origin = tmp_path / "origin.git"
            work = tmp_path / "work"
            advancer = tmp_path / "advancer"
            output_file = tmp_path / "github_output"
            subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
            subprocess.run(["git", "clone", str(origin), str(work)], check=True, capture_output=True)
            _git(work, "config", "user.email", "ci@example.invalid")
            _git(work, "config", "user.name", "CI")
            _git(work, "checkout", "-b", "dev")

            for rel in (
                "scripts/component_boundary.py",
                "docs/02-architecture/component-boundary.yaml",
            ):
                dst = work / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(repo_root / rel, dst)
            wf_dst = work / ".github" / "workflows" / "branch-ci.yml"
            wf_dst.parent.mkdir(parents=True, exist_ok=True)
            wf_dst.write_text("name: Branch CI Gate\n", encoding="utf-8")
            (work / ".orchestrator").mkdir(parents=True, exist_ok=True)
            (work / ".orchestrator" / "supervisor.py").write_text("v = 1\n", encoding="utf-8")
            _git(work, "add", "-A")
            _git(work, "commit", "-m", "initial dev seed")
            _git(work, "push", "-u", "origin", "dev")

            # PR branch touches tooling + delivery (not branch-ci.yml, not product).
            _git(work, "checkout", "-b", "task/TOOLING-PR-1", "dev")
            (work / ".orchestrator" / "supervisor.py").write_text("v = 2\n", encoding="utf-8")
            (work / ".github" / "workflows" / "pr-fast-ci.yml").write_text(
                "name: PR Fast CI\n", encoding="utf-8"
            )
            _git(work, "add", "-A")
            _git(work, "commit", "-m", "pr updates tooling and delivery")
            pr_head = _git(work, "rev-parse", "HEAD")

            # dev independently advances with a product change + evidence (like #9396).
            subprocess.run(["git", "clone", str(origin), str(advancer)], check=True, capture_output=True)
            _git(advancer, "config", "user.email", "ci@example.invalid")
            _git(advancer, "config", "user.name", "CI")
            _git(advancer, "checkout", "dev")
            (advancer / "services" / "research").mkdir(parents=True, exist_ok=True)
            (advancer / "services" / "research" / "new_bounds.py").write_text(
                "LIMIT = 10\n", encoding="utf-8"
            )
            ev_dir = advancer / "docs" / "deployment" / "evidence" / "DEV-PROD-1"
            ev_dir.mkdir(parents=True, exist_ok=True)
            (ev_dir / "evidence.json").write_text("{}\n", encoding="utf-8")
            _git(advancer, "add", "-A")
            _git(advancer, "commit", "-m", "dev updates research product")
            dev_tip = _git(advancer, "rev-parse", "HEAD")
            _git(advancer, "push", "origin", "dev")

            # Replay 1: pull_request event (merge [dev_tip, pr_head], diff dev_tip..pr_head).
            _git(work, "fetch", "origin", "dev")
            _git(work, "checkout", "--detach", dev_tip)
            _git(work, "merge", "--no-ff", "--no-edit", "-m", "Merge pr", pr_head)
            pr_proc, pr_outputs, pr_gates = _replay_classify(
                work, output_file, base_sha=dev_tip, head_sha=pr_head
            )
            self.assertEqual(pr_proc.returncode, 0, pr_proc.stderr)

            # Replay 2: workflow_dispatch PR event via prepare_dispatch_merge (pin + downstream).
            def _pr_loader(pr_num: int, head_ref: str, head_sha: str):
                def _load(_repo: str, num: int) -> dict:
                    self.assertEqual(num, pr_num)
                    return {
                        "state": "open",
                        "base": {"ref": "dev"},
                        "head": {"ref": head_ref, "sha": head_sha},
                    }
                return _load

            _git(work, "checkout", "--detach", pr_head)
            pinned = fast.prepare_dispatch_merge(
                event="workflow_dispatch",
                expected_head_sha=pr_head,
                pr_number="9399",
                base_ref="dev",
                ref_name="task/TOOLING-PR-1",
                github_sha=pr_head,
                repo="ajoe734/pantheon",
                pin_base=True,
                root=work,
                pr_loader=_pr_loader(9399, "task/TOOLING-PR-1", pr_head),
            )
            _git(work, "checkout", "--detach", pr_head)
            fast.prepare_dispatch_merge(
                event="workflow_dispatch",
                expected_head_sha=pr_head,
                pr_number="9399",
                base_ref="dev",
                pinned_base_sha=pinned["base_sha"],
                expected_merge_tree=pinned["merge_tree"],
                require_pinned_base=True,
                root=work,
            )
            # Tests still run on the merged tree containing both dev and PR changes.
            self.assertTrue((work / "services" / "research" / "new_bounds.py").is_file())
            self.assertEqual(
                (work / ".orchestrator" / "supervisor.py").read_text(encoding="utf-8"),
                "v = 2\n",
            )

            disp_proc, disp_outputs, disp_gates = _replay_classify(
                work,
                output_file,
                base_sha="",
                head_sha=pr_head,
                dispatch_pr_number="9399",
                pinned_base_sha=pinned["base_sha"],
                expected_head_sha=pr_head,
            )
            self.assertEqual(disp_proc.returncode, 0, disp_proc.stderr)
            self.assertEqual(disp_outputs, pr_outputs)
            self.assertEqual(disp_gates, pr_gates)
            self.assertTrue(disp_outputs["product_touched"])
            self.assertTrue(disp_outputs["development_tooling_touched"])
            self.assertTrue(disp_outputs["delivery_touched"])
            self.assertFalse(disp_outputs["tooling_only"])
            self.assertEqual(disp_gates, set(gate_names))
            self.assertIn("Run product or mixed smoke gate", disp_gates)

            # Counterexample: old HEAD^1..HEAD diff on the same merged checkout drops product smoke.
            old_proc = subprocess.run(
                [sys.executable, "scripts/component_boundary.py", "--base", "HEAD^1", "--head", "HEAD", "--json"],
                cwd=work,
                check=True,
                capture_output=True,
                text=True,
            )
            old_cls = json.loads(old_proc.stdout)
            self.assertFalse(old_cls["product_touched"])
            old_gates = {
                name for name, expr in gate_conditions.items() if _evaluate_condition(expr, old_cls)
            }
            self.assertNotIn("Run product or mixed smoke gate", old_gates)

            # Fail-closed checks: empty or mismatched PINNED_BASE_SHA / EXPECTED_HEAD_SHA.
            for bad_base, bad_head in (
                ("", pr_head),
                ("0" * 40, pr_head),
                (pr_head, pr_head),
                (pinned["base_sha"], ""),
                (pinned["base_sha"], "0" * 40),
                (pinned["base_sha"], dev_tip),
            ):
                with self.subTest(bad_base=bad_base, bad_head=bad_head):
                    bad_proc, _, _ = _replay_classify(
                        work,
                        output_file,
                        base_sha="",
                        head_sha=pr_head,
                        dispatch_pr_number="9399",
                        pinned_base_sha=bad_base,
                        expected_head_sha=bad_head,
                    )
                    self.assertNotEqual(bad_proc.returncode, 0)

            # Control case: tooling-only PR cut from dev_tip with no concurrent product advance.
            _git(work, "checkout", "-b", "task/TOOLING-ONLY-2", dev_tip)
            (work / ".orchestrator" / "supervisor.py").write_text("v = 3\n", encoding="utf-8")
            _git(work, "add", ".orchestrator/supervisor.py")
            _git(work, "commit", "-m", "tooling only change")
            ctrl_head = _git(work, "rev-parse", "HEAD")

            _git(work, "checkout", "--detach", dev_tip)
            _git(work, "merge", "--no-ff", "--no-edit", "-m", "Merge ctrl", ctrl_head)
            ctrl_pr_proc, ctrl_pr_out, ctrl_pr_gates = _replay_classify(
                work, output_file, base_sha=dev_tip, head_sha=ctrl_head
            )
            self.assertEqual(ctrl_pr_proc.returncode, 0, ctrl_pr_proc.stderr)

            _git(work, "checkout", "--detach", ctrl_head)
            ctrl_pinned = fast.prepare_dispatch_merge(
                event="workflow_dispatch",
                expected_head_sha=ctrl_head,
                pr_number="9400",
                base_ref="dev",
                ref_name="task/TOOLING-ONLY-2",
                github_sha=ctrl_head,
                repo="ajoe734/pantheon",
                pin_base=True,
                root=work,
                pr_loader=_pr_loader(9400, "task/TOOLING-ONLY-2", ctrl_head),
            )
            ctrl_disp_proc, ctrl_disp_out, ctrl_disp_gates = _replay_classify(
                work,
                output_file,
                base_sha="",
                head_sha=ctrl_head,
                dispatch_pr_number="9400",
                pinned_base_sha=ctrl_pinned["base_sha"],
                expected_head_sha=ctrl_head,
            )
            self.assertEqual(ctrl_disp_proc.returncode, 0, ctrl_disp_proc.stderr)
            self.assertEqual(ctrl_disp_out, ctrl_pr_out)
            self.assertEqual(ctrl_disp_gates, ctrl_pr_gates)
            self.assertEqual(
                ctrl_disp_out,
                {
                    "tooling_only": True,
                    "development_tooling_touched": True,
                    "product_touched": False,
                    "delivery_touched": False,
                },
            )
            self.assertEqual(
                ctrl_disp_gates,
                {
                    "Run tooling smoke gate",
                    "Run tooling integration-authority gate",
                },
            )


PR_FAST_CI_WORKFLOW_PATH = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "pr-fast-ci.yml"
PERSONA_OWNER_CONTRACT_WORKFLOW_PATH = (
    Path(__file__).resolve().parents[1] / ".github" / "workflows" / "persona-owner-contract.yml"
)
STAGE0_WORKFLOW_PATH = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "stage-0-ci.yml"
REQUIRED_DEV_BRANCH_CI_CHECKS = (
    "Commit trailers",
    "Runtime mirror guard",
    "Smoke acceptance",
    "Service suites",
)
REQUIRED_DEV_PR_FAST_CHECKS = (
    "Commit trailers",
    "Runtime mirror guard",
    "PR fast checks",
)
REQUIRED_SERVICE_SUITE_LEGS = (
    "service-suites-postgres",
    "service-suites-heavy",
    "service-suites-runtime",
    "service-suites-misc",
    "test-inventory-guard",
    "test-sweep",
    "packaging",
    "research-suite",
)


def _workflow_on(workflow: dict) -> dict:
    # PyYAML 1.1 loads bare `on:` as boolean True.
    triggers = workflow.get("on")
    if triggers is None:
        triggers = workflow.get(True)
    return triggers if isinstance(triggers, dict) else {}


def _evaluate_job_event_if(
    expr: str | None,
    *,
    event_name: str,
    base_ref: str = "",
    pr_number: str = "",
    docs_only: str = "false",
    persona_contract_matched: str = "true",
    needs_results: dict[str, str] | None = None,
) -> bool:
    """Evaluate a job-level GitHub Actions event/base_ref/docs-only condition."""
    if not expr:
        return True
    cleaned = expr.strip()
    if cleaned.startswith("${{") and cleaned.endswith("}}"):
        cleaned = cleaned[3:-2].strip()
    if cleaned == "always()":
        return True
    results = {"prepare-merge": "success", "trailers": "success", "generated-files": "success"}
    if needs_results:
        results.update(needs_results)
    py_expr = cleaned
    py_expr = py_expr.replace("!cancelled()", "True")
    py_expr = py_expr.replace("always()", "True")
    py_expr = py_expr.replace("github.event_name", repr(event_name))
    py_expr = py_expr.replace("github.base_ref", repr(base_ref))
    py_expr = py_expr.replace("inputs.pr_number", repr(pr_number))
    py_expr = py_expr.replace("needs.docs-only.outputs.docs_only", repr(docs_only))
    py_expr = py_expr.replace(
        "needs.prepare-merge.outputs.persona_owner_contract_matched",
        repr(persona_contract_matched),
    )
    py_expr = re.sub(
        r"needs\.([\w-]+)\.result",
        lambda m: repr(results.get(m.group(1), "success")),
        py_expr,
    )
    py_expr = py_expr.replace("||", " or ").replace("&&", " and ")
    if "github." in py_expr or "inputs." in py_expr or "needs." in py_expr:
        raise AssertionError(f"unsupported expression token in job condition: {expr!r}")
    return bool(eval(py_expr))  # noqa: S307 - controlled workflow file expression


def _assert_dev_pr_and_moved_job_contract(
    branch_ci: dict,
    stage0_ci: dict,
    pr_fast_ci: dict | None = None,
) -> None:
    """Fail when a required dev check disappears/skips dev PRs or a moved job loses dev push/schedule."""
    b_on = _workflow_on(branch_ci)
    b_pr_branches = list((b_on.get("pull_request") or {}).get("branches") or [])
    b_push_branches = list((b_on.get("push") or {}).get("branches") or [])
    b_dispatch_inputs = dict((b_on.get("workflow_dispatch") or {}).get("inputs") or {})
    if "dev" in b_pr_branches:
        raise AssertionError("branch-ci.yml must not trigger full suite on pull_request to dev")
    if "master" not in b_pr_branches:
        raise AssertionError("branch-ci.yml must keep pull_request trigger on master")
    if "dev" not in b_push_branches:
        raise AssertionError("branch-ci.yml must keep push trigger on dev")
    for req_input in ("expected_head_sha", "promote_pr_number", "pr_number", "base_ref"):
        if req_input not in b_dispatch_inputs:
            raise AssertionError(f"branch-ci.yml workflow_dispatch missing input: {req_input}")

    fast_doc = pr_fast_ci if pr_fast_ci is not None else yaml.safe_load(PR_FAST_CI_WORKFLOW_PATH.read_text(encoding="utf-8"))
    f_on = _workflow_on(fast_doc)
    f_pr_branches = list((f_on.get("pull_request") or {}).get("branches") or [])
    if "dev" not in f_pr_branches:
        raise AssertionError("pr-fast-ci.yml must trigger on pull_request to dev")
    f_job_names = {job.get("name") for job in (fast_doc.get("jobs") or {}).values() if job.get("name")}
    for check_name in REQUIRED_DEV_PR_FAST_CHECKS:
        if check_name not in f_job_names:
            raise AssertionError(f"pr-fast-ci.yml missing required fast check: {check_name}")
    for full_only in ("Smoke acceptance", "Service suites"):
        if full_only in f_job_names:
            raise AssertionError(
                f"pr-fast-ci.yml must not define full-CI required check {full_only!r}"
            )

    b_jobs = branch_ci.get("jobs") or {}
    by_name = {job.get("name"): (jid, job) for jid, job in b_jobs.items() if job.get("name")}
    for check_name in REQUIRED_DEV_BRANCH_CI_CHECKS:
        if check_name not in by_name:
            raise AssertionError(f"Required dev check disappeared from branch-ci.yml: {check_name}")
        _jid, job = by_name[check_name]
        if not _evaluate_job_event_if(
            job.get("if"), event_name="workflow_dispatch", base_ref="dev", pr_number="123"
        ):
            raise AssertionError(f"Required dev check {check_name!r} stopped running on dev pull requests")

    service_suites = b_jobs.get("service-suites") or {}
    needs = list(service_suites.get("needs") or [])
    for leg in REQUIRED_SERVICE_SUITE_LEGS:
        if leg not in needs:
            raise AssertionError(f"Service suites aggregator missing required leg: {leg}")
        if leg not in b_jobs:
            raise AssertionError(f"branch-ci.yml missing required Service suites leg job: {leg}")
        if not _evaluate_job_event_if(
            b_jobs[leg].get("if"), event_name="workflow_dispatch", base_ref="dev", pr_number="123"
        ):
            raise AssertionError(f"Required Service suites leg {leg!r} stopped running on dev pull requests")

    # Any branch-ci job moved off dev PR dispatch must retain dev push (or schedule) coverage.
    b_has_schedule = bool(b_on.get("schedule"))
    for jid, job in b_jobs.items():
        runs_on = str(job.get("runs-on") or "")
        if "self-hosted" in runs_on:
            raise AssertionError(f"branch-ci.yml job {jid} must not use self-hosted runner")
        if not _evaluate_job_event_if(
            job.get("if"), event_name="workflow_dispatch", base_ref="dev", pr_number="123"
        ):
            runs_on_dev_push = "dev" in b_push_branches and _evaluate_job_event_if(
                job.get("if"), event_name="push", base_ref=""
            )
            if not (runs_on_dev_push or b_has_schedule):
                raise AssertionError(
                    f"branch-ci.yml job {jid!r} moved off dev PRs has no remaining dev push or schedule trigger"
                )

    # Stage 0 jobs moved off dev PRs must retain a schedule or dev push trigger.
    s_on = _workflow_on(stage0_ci)
    s_pr_branches = list((s_on.get("pull_request") or {}).get("branches") or [])
    s_push_branches = list((s_on.get("push") or {}).get("branches") or [])
    s_has_schedule = bool(s_on.get("schedule"))
    if "dev" not in s_pr_branches and not (s_has_schedule or "dev" in s_push_branches):
        raise AssertionError("stage-0-ci.yml moved off dev PRs has no remaining dev push or schedule trigger")
    for jid, job in (stage0_ci.get("jobs") or {}).items():
        if "self-hosted" in str(job.get("runs-on") or ""):
            raise AssertionError(f"stage-0-ci.yml job {jid} must not use self-hosted runner")


class BranchCiRunnerBudgetAndRequiredChecksTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.branch_ci = _load_workflow()
        cls.stage0_ci = yaml.safe_load(STAGE0_WORKFLOW_PATH.read_text(encoding="utf-8"))

    def test_real_workflows_satisfy_required_checks_and_moved_job_coverage_contract(self) -> None:
        pr_fast_ci = yaml.safe_load(PR_FAST_CI_WORKFLOW_PATH.read_text(encoding="utf-8"))
        _assert_dev_pr_and_moved_job_contract(self.branch_ci, self.stage0_ci, pr_fast_ci)

    def test_contract_rejects_full_checks_in_fast_workflow_or_dev_pr_in_branch_ci(self) -> None:
        pr_fast_ci = yaml.safe_load(PR_FAST_CI_WORKFLOW_PATH.read_text(encoding="utf-8"))
        for bad_name in ("Smoke acceptance", "Service suites"):
            mutated_fast = yaml.safe_load(PR_FAST_CI_WORKFLOW_PATH.read_text(encoding="utf-8"))
            mutated_fast["jobs"]["placeholder"] = {"name": bad_name, "if": "false", "runs-on": "ubuntu-24.04"}
            with self.assertRaisesRegex(AssertionError, f"must not define full-CI required check.*{bad_name}"):
                _assert_dev_pr_and_moved_job_contract(self.branch_ci, self.stage0_ci, mutated_fast)

        mutated_branch = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
        _workflow_on(mutated_branch)["pull_request"]["branches"].append("dev")
        with self.assertRaisesRegex(AssertionError, "must not trigger full suite on pull_request to dev"):
            _assert_dev_pr_and_moved_job_contract(mutated_branch, self.stage0_ci, pr_fast_ci)

    def test_packaging_and_research_run_on_dev_pr_like_on_dev_push(self) -> None:
        for job_id in ("packaging", "research-suite"):
            job = self.branch_ci["jobs"][job_id]
            cond = job.get("if")
            with self.subTest(job_id=job_id):
                for base_ref in ("dev", "master"):
                    self.assertTrue(_evaluate_job_event_if(cond, event_name="pull_request", base_ref=base_ref, docs_only="false"))
                    self.assertFalse(_evaluate_job_event_if(cond, event_name="pull_request", base_ref=base_ref, docs_only="true"))
                self.assertTrue(_evaluate_job_event_if(cond, event_name="push", base_ref="", docs_only=""))
                self.assertTrue(_evaluate_job_event_if(cond, event_name="workflow_dispatch", base_ref="", docs_only=""))

    def test_contract_fails_when_packaging_or_research_leaves_service_suites(self) -> None:
        for job_id in ("packaging", "research-suite"):
            with self.subTest(job_id=job_id):
                mutated = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
                mutated["jobs"]["service-suites"]["needs"].remove(job_id)
                with self.assertRaisesRegex(AssertionError, f"missing required leg: {job_id}"):
                    _assert_dev_pr_and_moved_job_contract(mutated, self.stage0_ci)

                mutated = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
                mutated["jobs"][job_id]["if"] = "${{ github.event_name != 'workflow_dispatch' || inputs.pr_number == '' }}"
                with self.assertRaisesRegex(AssertionError, f"{job_id}.*stopped running on dev pull requests"):
                    _assert_dev_pr_and_moved_job_contract(mutated, self.stage0_ci)

    def test_dev_push_trigger_and_cancel_policy_remain_unchanged(self) -> None:
        triggers = _workflow_on(self.branch_ci)
        self.assertEqual(
            triggers["push"]["branches"],
            ["hotfix/**", "dev", "publish/**", "master"],
        )
        self.assertEqual(
            self.branch_ci["concurrency"]["group"],
            "branch-ci-${{ github.workflow }}-${{ github.event_name == 'workflow_dispatch' && inputs.pr_number != '' && format('pr-{0}-{1}', inputs.pr_number, inputs.expected_head_sha) || format('{0}-{1}', github.event_name, github.ref) }}",
        )
        self.assertEqual(
            self.branch_ci["concurrency"]["cancel-in-progress"],
            "${{ !(github.event_name == 'push' && github.ref == 'refs/heads/dev') && !(github.event_name == 'workflow_dispatch' && inputs.pr_number != '') }}",
        )

    def test_contract_fails_when_required_check_name_disappears(self) -> None:
        mutated = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
        mutated["jobs"]["smoke"]["name"] = "Renamed smoke"
        with self.assertRaisesRegex(AssertionError, "Required dev check disappeared.*Smoke acceptance"):
            _assert_dev_pr_and_moved_job_contract(mutated, self.stage0_ci)

    def test_contract_fails_when_required_check_skips_dev_pull_requests(self) -> None:
        mutated = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
        mutated["jobs"]["trailers"]["if"] = "${{ github.event_name != 'workflow_dispatch' || inputs.pr_number == '' }}"
        with self.assertRaisesRegex(AssertionError, "stopped running on dev pull requests"):
            _assert_dev_pr_and_moved_job_contract(mutated, self.stage0_ci)

    def test_contract_fails_when_moved_job_has_no_dev_push_or_schedule(self) -> None:
        mutated_branch = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
        mutated_branch["jobs"]["docs-only"]["if"] = "${{ github.event_name == 'release' }}"
        with self.assertRaisesRegex(AssertionError, "no remaining dev push or schedule trigger"):
            _assert_dev_pr_and_moved_job_contract(mutated_branch, self.stage0_ci)

        mutated_stage0 = yaml.safe_load(STAGE0_WORKFLOW_PATH.read_text(encoding="utf-8"))
        _workflow_on(mutated_stage0).pop("schedule", None)
        with self.assertRaisesRegex(AssertionError, "no remaining dev push or schedule trigger"):
            _assert_dev_pr_and_moved_job_contract(self.branch_ci, mutated_stage0)

    def test_persona_owner_contract_moved_off_pr_and_called_post_approval_intact(self) -> None:
        poc = yaml.safe_load(PERSONA_OWNER_CONTRACT_WORKFLOW_PATH.read_text(encoding="utf-8"))
        poc_on = _workflow_on(poc)
        self.assertNotIn("pull_request", poc_on)
        self.assertIn("workflow_call", poc_on)
        self.assertIn("workflow_dispatch", poc_on)
        self.assertEqual(poc["name"], "Persona Owner Contract")
        self.assertEqual(poc["permissions"], {"contents": "read"})
        contract_job = poc["jobs"]["contract"]
        self.assertEqual(contract_job["name"], "Persona provisioning owner contracts")
        self.assertEqual(contract_job["runs-on"], "ubuntu-latest")
        self.assertEqual(contract_job["timeout-minutes"], 30)
        self.assertEqual(contract_job["services"]["postgres"]["image"], "postgres:16-alpine")
        self.assertEqual(
            contract_job["env"],
            {
                "GOV_APPROVAL_TEST_DSN": "postgresql://postgres@127.0.0.1:5432/gov_approval_test",
                "TEST_DATABASE_URL": "postgresql://postgres@127.0.0.1:5432/gov_approval_test",
            },
        )
        steps = contract_job["steps"]
        names = [s.get("name") for s in steps]
        self.assertIn("Prepare merged PR tree", names)
        self.assertIn("Fetch immutable lease controller for compensation fixtures", names)
        self.assertLess(
            names.index("Prepare merged PR tree"),
            names.index("Fetch immutable lease controller for compensation fixtures"),
        )
        self.assertIn("Verify shipped Governance image candidate validators", names)
        verify_step = next(
            s for s in steps if s.get("name") == "Verify real owners, paper scope, renewal and durable receipt reload"
        )
        expected_targets = [
            "scripts/test_dev_release_artifacts.py",
            "scripts/test_dev_release_artifact_driver.py",
            "scripts/test_capture_dev_artifact_baseline.py",
            "scripts/test_dev_candidate_receipt.py",
            "scripts/test_dev_remote_guarded_exec.py",
            "scripts/test_fetch_dev_artifact_evidence.py",
            "scripts/test_dev_artifact_compensation_evidence.py",
            "scripts/test_deploy_nonprod_artifact_restore.py",
            "scripts/test_nonprod_dev_artifact_workflow.py",
            "scripts/test_dev_deployment_tenant.py",
            "scripts/test_dev_paper_release_stimulus.py",
            "scripts/test_bootstrap_dev_paper_baseline.py",
            "scripts/test_dev_paper_diagnostics_failure_path.py",
            "services/control-plane/bff/tests/test_persona_*contract.py",
            "services/control-plane/bff/test_persona_provisioning_coordinator.py",
            "tests/persona_capital_write_owner/test_persistent_owners.py",
            "services/persona-evaluator-agent/test_persona_evaluator_agent.py",
            "scripts/test_issue_dev_paper_principals.py",
            "scripts/test_dev_paper_principal_renewal.py",
            "services/governance/test_paper_approval_scope.py",
            "services/governance/test_decision_journal.py",
            "services/control-plane/bff/governance/test_decision_journal_write_owner.py",
            "tests/agora_write_owner/",
            "services/governance/test_paper_approval_postgres.py",
            "services/governance/test_approval_authority_postgres.py",
            "services/governance/test_governance_api.py",
            "services/registry/test_paper_scope_registry.py",
            "services/registry/test_owner_durability.py",
            "services/deployment/test_paper_scope_service.py",
            "services/runtime-manager/test_paper_scope_deploy_authority.py",
        ]
        self.assertEqual(len(expected_targets), 30)
        for target in expected_targets:
            self.assertIn(target, verify_step["run"])

        # Caller job in branch-ci.yml runs ONLY on dev PR workflow_dispatch when path-matched.
        caller = self.branch_ci["jobs"]["persona-owner-contract"]
        self.assertTrue(
            _evaluate_job_event_if(
                caller["if"], event_name="workflow_dispatch", pr_number="9399", persona_contract_matched="true"
            )
        )
        self.assertFalse(
            _evaluate_job_event_if(
                caller["if"], event_name="workflow_dispatch", pr_number="9399", persona_contract_matched="false"
            )
        )
        self.assertFalse(
            _evaluate_job_event_if(
                caller["if"], event_name="push", pr_number="", persona_contract_matched="true"
            )
        )
        self.assertFalse(
            _evaluate_job_event_if(
                caller["if"], event_name="pull_request", base_ref="master", pr_number="", persona_contract_matched="true"
            )
        )
        self.assertFalse(
            _evaluate_job_event_if(
                caller["if"], event_name="workflow_dispatch", pr_number="", persona_contract_matched="true"
            )
        )

    def test_parallel_service_suites_isolate_shared_stores_and_databases(self) -> None:
        # Heavy leg: incidents and postmortems share /tmp/pantheon/incidents by default,
        # so they must have distinct data dirs and must not launch concurrently.
        heavy_steps = self.branch_ci["jobs"]["service-suites-heavy"]["steps"]
        heavy_run = next(
            s["run"] for s in heavy_steps
            if "pytest" in s.get("run", "") and "services/incidents" in s.get("run", "")
        )
        self.assertIn("INCIDENTS_DATA_DIR=\"$RUNNER_TEMP/heavy-data/incidents/data\"", heavy_run)
        self.assertIn("POSTMORTEMS_DATA_DIR=\"$RUNNER_TEMP/heavy-data/postmortems/data\"", heavy_run)
        for line in heavy_run.splitlines():
            if "services/incidents" in line or "services/postmortems" in line:
                self.assertNotIn("& ", line, f"incidents/postmortems must not run concurrently: {line}")

        # Misc leg: persona and evolution both read EVOLUTION_DATA_DIR and INCIDENT_DATA_DIR.
        misc_steps = self.branch_ci["jobs"]["service-suites-misc"]["steps"]
        misc_run = next(s["run"] for s in misc_steps if "services/persona" in s.get("run", ""))
        self.assertIn("EVOLUTION_DATA_DIR=\"$RUNNER_TEMP/misc-data/persona/evo\"", misc_run)
        self.assertIn("EVOLUTION_DATA_DIR=\"$RUNNER_TEMP/misc-data/evolution/evo\"", misc_run)
        self.assertIn("INCIDENT_DATA_DIR=\"$RUNNER_TEMP/misc-data/persona/inc\"", misc_run)
        self.assertIn("INCIDENT_DATA_DIR=\"$RUNNER_TEMP/misc-data/evolution/inc\"", misc_run)

        # Postgres leg: dedicated DBs per concurrent slot while keeping gov_approval_test
        # for deployment and governance (sequential in one slot).
        pg_steps = self.branch_ci["jobs"]["service-suites-postgres"]["steps"]
        pg_create = next(s["run"] for s in pg_steps if s.get("id") == "service_pg")
        pg_run = next(s["run"] for s in pg_steps if "services/governance" in s.get("run", ""))
        for db in ("gov_approval_test", "consultation_test", "trade_journey_test", "trade_journey_rankings_test"):
            self.assertIn(f'"$bin/createdb" {db}', pg_create)
        self.assertIn("for db in consultation_test trade_journey_rankings_test; do", pg_create)
        self.assertIn("DATABASE_URL=postgresql://postgres@127.0.0.1:5432/consultation_test", pg_run)
        self.assertEqual(pg_run.count("GOV_APPROVAL_TEST_DSN=postgresql://postgres@127.0.0.1:5432/gov_approval_test"), 2)
        self.assertLess(pg_run.index("services/deployment"), pg_run.index("services/governance"))
        self.assertIn('for pid in "$p_cons" "$p_gov" "$p_tj"; do', pg_run)
        for slot in ("cons", "gov", "tj"):
            self.assertIn(f") & p_{slot}=$!", pg_run)
        self.assertIn("TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:5432/trade_journey_test", pg_run)
        self.assertIn("DATABASE_URL=postgresql://postgres@127.0.0.1:5432/trade_journey_rankings_test", pg_run)
        for line in pg_run.splitlines():
            if "services/deployment" in line or "services/governance" in line:
                self.assertNotIn("& ", line, f"deployment/governance share gov_approval_test: {line}")

    def test_tooling_smoke_gate_keeps_tmpdir_inside_bwrap_writable_boundary(self) -> None:
        smoke_steps = self.branch_ci["jobs"]["smoke"]["steps"]
        tooling_step = next(s for s in smoke_steps if s.get("name") == "Run tooling smoke gate")
        run_script = tooling_step["run"]
        # Regression guard for CI_RUNNER_LOAD_SMOKE_EROFS_8198: bwrap worker sandboxes mount
        # "/" read-only and expose /tmp and /var/tmp as writable. Pointing TMPDIR at
        # $RUNNER_TEMP (/home/runner/work/_temp) makes sandboxed fake workers fail with EROFS.
        self.assertNotIn('TMPDIR="$RUNNER_TEMP', run_script)
        self.assertIn('mktemp -d /tmp/pantheon-tooling-smoke.XXXXXX', run_script)
        self.assertIn('TMPDIR="$tooling_tmp/unittest"', run_script)
        self.assertIn('TMPDIR="$tooling_tmp/pytest"', run_script)
        self.assertIn("::group::tooling-smoke/unittest", run_script)
        self.assertIn("::group::tooling-smoke/pytest", run_script)


class TestWallClockGuardWiringTests(unittest.TestCase):
    """The wall-clock check runs inside the existing Test inventory guard job, after the inventory check."""

    def test_wall_clock_check_is_a_step_of_the_inventory_guard_job_after_the_inventory_check(self) -> None:
        workflow = _load_workflow()
        job = workflow["jobs"]["test-inventory-guard"]
        self.assertEqual(job["name"], "Test inventory guard")
        run_script = "\n".join(step.get("run", "") for step in job["steps"])
        inventory = run_script.index("python3 scripts/ci_test_inventory.py check")
        wall_clock = run_script.index("python3 scripts/check_test_wall_clock.py check")
        self.assertLess(inventory, wall_clock)
        self.assertIn("scripts/test_check_test_wall_clock.py", run_script)
        # No second job for it: the check name set is unchanged.
        self.assertEqual(
            [name for name, j in workflow["jobs"].items() if "check_test_wall_clock" in json.dumps(j)],
            ["test-inventory-guard"],
        )


class CiTestInventoryBatchingParityTests(unittest.TestCase):
    """Prove ci_test_inventory batching keeps selection, failure/timeout, and isolation parity."""

    def test_plan_batches_preserves_exact_sweep_selection_and_directory_isolation(self) -> None:
        from scripts import ci_test_inventory as inv

        all_sweep = inv.sweep_files()
        self.assertTrue(all_sweep)
        shards_n = 2
        seen: list[str] = []
        for s in range(shards_n):
            shard_files = [f for f in all_sweep if inv.shard_of(f, shards_n) == s]
            batches = inv.plan_batches(shard_files, batch_size=inv.DEFAULT_BATCH_SIZE)
            for batch in batches:
                self.assertTrue(batch)
                self.assertLessEqual(len(batch), inv.DEFAULT_BATCH_SIZE)
                if len(batch) > 1:
                    # Every multi-file batch shares one parent directory (same conftest chain, unique basenames)
                    parents = {Path(f).parent.as_posix() for f in batch}
                    self.assertEqual(len(parents), 1, f"batch crossed directories: {batch}")
                    self.assertEqual(len({Path(f).name for f in batch}), len(batch))
                    for f in batch:
                        self.assertNotIn(f, inv.ISOLATED_FILES)
                seen.extend(batch)
            # batch_size=1 disables batching cleanly
            unbatched = inv.plan_batches(shard_files, batch_size=1)
            self.assertEqual([b[0] for b in unbatched], shard_files)
            self.assertTrue(all(len(b) == 1 for b in unbatched))
        self.assertEqual(sorted(seen), sorted(all_sweep))
        self.assertEqual(len(seen), len(set(seen)))

        # Every declared isolated file exists in the repository (or sweep set) and stays solo
        for iso in inv.ISOLATED_STATE_FILES:
            self.assertTrue((inv.REPO_ROOT / iso).is_file(), f"missing isolated file: {iso}")

    def test_batch_failure_and_collection_error_reporting_matches_unbatched(self) -> None:
        from scripts import ci_test_inventory as inv

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            pkg = root / "pkg"
            pkg.mkdir()
            (pkg / "test_pass_a.py").write_text("def test_ok():\n    assert 1 + 1 == 2\n", encoding="utf-8")
            (pkg / "test_fail_b.py").write_text("def test_boom():\n    assert False, 'expected_boom'\n", encoding="utf-8")
            (pkg / "test_empty_c.py").write_text("HELPER = 42\n", encoding="utf-8")
            (pkg / "test_syntax_d.py").write_text("def broken(:\n    pass\n", encoding="utf-8")
            files = ["pkg/test_empty_c.py", "pkg/test_fail_b.py", "pkg/test_pass_a.py", "pkg/test_syntax_d.py"]

            res_unbatched = root / "unbatched.json"
            res_batched = root / "batched.json"
            rc_unbatched = inv.run_shard(0, 1, 2, 30.0, str(res_unbatched), only=files, batch_size=1, root=root)
            rc_batched = inv.run_shard(0, 1, 2, 30.0, str(res_batched), only=files, batch_size=10, root=root)

            self.assertEqual(rc_unbatched, 1)
            self.assertEqual(rc_batched, 1)
            u_by_file = {r["file"]: r for r in json.loads(res_unbatched.read_text(encoding="utf-8"))}
            b_by_file = {r["file"]: r for r in json.loads(res_batched.read_text(encoding="utf-8"))}
            self.assertEqual(set(u_by_file), set(b_by_file))
            for f in files:
                self.assertEqual(u_by_file[f]["ok"], b_by_file[f]["ok"], f)
                self.assertEqual(u_by_file[f]["rc"], b_by_file[f]["rc"], f)
                self.assertEqual(u_by_file[f]["failed"], b_by_file[f]["failed"], f)
            self.assertTrue(b_by_file["pkg/test_pass_a.py"]["ok"])
            self.assertTrue(b_by_file["pkg/test_empty_c.py"]["ok"])
            self.assertFalse(b_by_file["pkg/test_fail_b.py"]["ok"])
            self.assertFalse(b_by_file["pkg/test_syntax_d.py"]["ok"])
            self.assertIn("pkg/test_fail_b.py::test_boom", b_by_file["pkg/test_fail_b.py"]["failed"])

    def test_batch_timeout_reporting_matches_unbatched(self) -> None:
        from scripts import ci_test_inventory as inv

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            pkg = root / "pkg"
            pkg.mkdir()
            (pkg / "test_fast.py").write_text("def test_fast():\n    assert True\n", encoding="utf-8")
            (pkg / "test_hang.py").write_text("import time\ndef test_hang():\n    time.sleep(10)\n", encoding="utf-8")
            files = ["pkg/test_fast.py", "pkg/test_hang.py"]

            res_batched = root / "timeout.json"
            rc = inv.run_shard(0, 1, 1, 1.5, str(res_batched), only=files, batch_size=10, root=root)
            self.assertEqual(rc, 1)
            by_file = {r["file"]: r for r in json.loads(res_batched.read_text(encoding="utf-8"))}
            self.assertTrue(by_file["pkg/test_fast.py"]["ok"])
            self.assertFalse(by_file["pkg/test_hang.py"]["ok"])
            self.assertEqual(by_file["pkg/test_hang.py"]["rc"], -9)
            self.assertIn("TIMEOUT", by_file["pkg/test_hang.py"]["summary"])

    def test_shared_state_collision_is_isolated_both_proactively_and_by_fallback(self) -> None:
        from scripts import ci_test_inventory as inv

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            pkg = root / "pkg"
            pkg.mkdir()
            (pkg / "test_a_mutator.py").write_text(
                "import os\ndef test_mutate():\n    os.environ['SWEEP_COLLISION_PROBE'] = 'dirty'\n",
                encoding="utf-8",
            )
            (pkg / "test_b_clean.py").write_text(
                "import os\ndef test_needs_clean_env():\n    assert 'SWEEP_COLLISION_PROBE' not in os.environ\n",
                encoding="utf-8",
            )
            files = ["pkg/test_a_mutator.py", "pkg/test_b_clean.py"]

            # Automatic fallback isolates the batch and passes both files just like unbatched mode.
            res_fb = root / "fallback.json"
            rc_fb = inv.run_shard(0, 1, 1, 30.0, str(res_fb), only=files, batch_size=10, root=root)
            self.assertEqual(rc_fb, 0)
            by_file = {r["file"]: r for r in json.loads(res_fb.read_text(encoding="utf-8"))}
            self.assertTrue(by_file["pkg/test_a_mutator.py"]["ok"])
            self.assertTrue(by_file["pkg/test_b_clean.py"]["ok"])

            # Proactive isolation splits the stateful file into its own 1-file batch.
            planned = inv.plan_batches(files, batch_size=10, isolated={"pkg/test_b_clean.py"})
            self.assertEqual(planned, [["pkg/test_b_clean.py"], ["pkg/test_a_mutator.py"]])


if __name__ == "__main__":
    unittest.main()
