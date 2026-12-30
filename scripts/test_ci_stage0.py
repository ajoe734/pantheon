from __future__ import annotations

import contextlib
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ci_stage0


class ParseWave1InventoryTests(unittest.TestCase):
    def test_extracts_service_ids_from_wave1_table(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            doc_path = Path(tmpdir) / "deploy.md"
            doc_path.write_text(
                "\n".join(
                    [
                        "intro",
                        "### 4.3 Wave 1 core service inventory",
                        "| Compose service id | Repo path / source |",
                        "|---|---|",
                        "| `router` | `services/control-plane/router/` |",
                        "| `lean` / future `runtime-manager` | `lean/`, `services/execution/runtime-manager/` |",
                        "### 4.4 Canonical port and health registry",
                    ]
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                ci_stage0.parse_wave1_inventory_ids(doc_path),
                ["router", "lean", "runtime-manager"],
            )


class ChangedTargetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = {
            "global_paths": [".github/**"],
            "targets": [
                {
                    "id": "router",
                    "changed_paths": ["services/control-plane/router/**"],
                    "verify": {"commands": ["python3 -m py_compile services/control-plane/router/main.py"]},
                },
                {
                    "id": "persona",
                    "changed_paths": ["services/control-plane/persona/**"],
                    "build": {
                        "context": "services/control-plane/persona",
                        "dockerfile": "services/control-plane/persona/Dockerfile",
                        "tag": "pantheon-stage0/persona",
                    },
                },
            ],
        }

    def test_service_specific_match_only_selects_that_target(self) -> None:
        report = ci_stage0.compute_changed_targets(
            self.config,
            ["services/control-plane/router/main.py"],
        )
        self.assertFalse(report["global_changed"])
        self.assertEqual(report["target_ids"], ["router"])
        self.assertEqual(report["verify_ids"], ["router"])
        self.assertEqual(report["build_ids"], [])

    def test_global_match_selects_every_target(self) -> None:
        report = ci_stage0.compute_changed_targets(
            self.config,
            [".github/workflows/stage-0-ci.yml"],
        )
        self.assertTrue(report["global_changed"])
        self.assertEqual(report["target_ids"], ["router", "persona"])
        self.assertEqual(report["verify_ids"], ["router"])
        self.assertEqual(report["build_ids"], ["persona"])


class ValidateConfigTests(unittest.TestCase):
    def test_load_config_requires_doc_matrix_reference(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            matrix_path = root / ".github" / "pantheon-stage0-matrix.json"
            matrix_path.parent.mkdir(parents=True, exist_ok=True)
            service_dir = root / "services" / "control-plane" / "router"
            service_dir.mkdir(parents=True, exist_ok=True)
            (service_dir / "main.py").write_text("print('ok')\n", encoding="utf-8")
            (service_dir / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")

            doc_path = root / "deploy.md"
            doc_path.write_text(
                "\n".join(
                    [
                        "### 4.3 Wave 1 core service inventory",
                        "| Compose service id | Repo path / source |",
                        "|---|---|",
                        "| `router` | `services/control-plane/router/` |",
                        "### 4.4 Canonical port and health registry",
                    ]
                ),
                encoding="utf-8",
            )

            matrix_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "baseline": {"setup": [], "commands": ["python3 -m py_compile scripts/ci_stage0.py"]},
                        "global_paths": ["scripts/ci_stage0.py"],
                        "targets": [
                            {
                                "id": "router",
                                "family": "delivery-platform",
                                "profile": "core-vm",
                                "repo_paths": ["services/control-plane/router"],
                                "changed_paths": ["services/control-plane/router/**"],
                                "verify": {"commands": ["python3 -m py_compile services/control-plane/router/main.py"]},
                                "build": {
                                    "context": "services/control-plane/router",
                                    "dockerfile": "services/control-plane/router/Dockerfile",
                                    "tag": "pantheon-stage0/router",
                                },
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            original_root = ci_stage0.ROOT
            try:
                ci_stage0.ROOT = root
                with self.assertRaises(ci_stage0.Stage0ConfigError):
                    ci_stage0.load_config(matrix_path, doc_path)
            finally:
                ci_stage0.ROOT = original_root


class RunShellCommandTests(unittest.TestCase):
    def test_pip_preflight_raises_clear_error_when_module_missing(self) -> None:
        with mock.patch("ci_stage0.importlib.util.find_spec", return_value=None):
            with self.assertRaises(ci_stage0.Stage0ConfigError) as ctx:
                ci_stage0.run_shell_command("python3 -m pip install -r requirements.txt")

        self.assertIn("python3 -m pip is unavailable", str(ctx.exception))

    def test_docker_preflight_raises_clear_error_when_binary_missing(self) -> None:
        with mock.patch("ci_stage0.shutil.which", return_value=None):
            with self.assertRaises(ci_stage0.Stage0ConfigError) as ctx:
                ci_stage0.run_shell_command("docker build --file Dockerfile .")

        self.assertIn("docker is required", str(ctx.exception))


class RunTargetTests(unittest.TestCase):
    def test_build_mode_passes_declared_build_args(self) -> None:
        config = {
            "targets": [
                {
                    "id": "research-qlib",
                    "build": {
                        "context": ".",
                        "dockerfile": "services/research/qlib/Dockerfile",
                        "tag": "pantheon-stage0/research-qlib",
                        "args": ["PANTHEON_INSTALL_UPSTREAM_DEPS=false"],
                    },
                }
            ]
        }
        args = SimpleNamespace(
            matrix=Path("unused"),
            doc=Path("unused"),
            compose=Path("nonexistent"),
            target_id="research-qlib",
            mode="build",
            tag_suffix="sha123",
        )

        with (
            mock.patch("ci_stage0.load_config", return_value=config),
            mock.patch("ci_stage0.run_shell_command") as run_shell_command,
        ):
            self.assertEqual(ci_stage0.cmd_run_target(args), 0)

        run_shell_command.assert_called_once_with(
            "docker build --file services/research/qlib/Dockerfile "
            "--build-arg PANTHEON_INSTALL_UPSTREAM_DEPS=false "
            "--tag pantheon-stage0/research-qlib:sha123 ."
        )


class ComposeParsingTests(unittest.TestCase):
    CONFIG = {
        "services": {
            "worker": {
                "build": {"context": "/repo", "dockerfile": "services/x/Dockerfile", "args": {"A": "b"}},
                "command": ["python", "-m", "services.x.worker"],
                "environment": {"DSN": "postgresql://u:p@postgres:5432/db", "UNSET": None},
            },
            "router": {"build": {"context": "/repo/services/router"}, "entrypoint": ["python", "/app/run.py"]},
            "openclaw-gateway": {"build": {"context": "/repo", "dockerfile": "integrations/openclaw/gateway/Dockerfile"}},
            "redis": {"image": "redis"},
        }
    }

    def _parse(self) -> dict[str, dict]:
        completed = subprocess.CompletedProcess([], 0, stdout=json.dumps(self.CONFIG), stderr="")
        with mock.patch("ci_stage0.subprocess.run", return_value=completed) as run:
            details = ci_stage0.parse_compose_services_details(Path("/repo/docker-compose.yml"))
        self.assertIn("--profile", run.call_args.args[0])
        return details

    def test_parses_resolved_compose_config_for_services_built_from_project_code(self) -> None:
        details = self._parse()
        self.assertEqual(list(details), ["worker", "router"])
        self.assertEqual(details["worker"]["command"], ["python", "-m", "services.x.worker"])
        self.assertEqual(details["worker"]["args"], ["A=b"])
        self.assertEqual(details["worker"]["dockerfile"], "services/x/Dockerfile")
        self.assertEqual(details["router"]["dockerfile"], "services/router/Dockerfile")
        self.assertEqual(details["router"]["entrypoint"], ["python", "/app/run.py"])

    def test_compose_failure_is_a_config_error(self) -> None:
        failed = subprocess.CompletedProcess([], 1, stdout="", stderr="bad compose")
        with mock.patch("ci_stage0.subprocess.run", return_value=failed):
            with self.assertRaises(ci_stage0.Stage0ConfigError):
                ci_stage0.parse_compose_services_details(Path("/repo/docker-compose.yml"))

    def test_images_group_services_sharing_a_dockerfile(self) -> None:
        details = {
            "a": {"context": ".", "dockerfile": "services/x/Dockerfile"},
            "b": {"context": ".", "dockerfile": "services/x/Dockerfile"},
        }
        with mock.patch("ci_stage0.parse_compose_services_details", return_value=details):
            images = ci_stage0.compose_images()
        self.assertEqual(list(images), ["services-x-Dockerfile"])
        self.assertEqual(list(images["services-x-Dockerfile"]["services"]), ["a", "b"])


class EntrypointResolutionTests(unittest.TestCase):
    def test_entrypoint_and_cmd_combine_and_compose_command_overrides_cmd(self) -> None:
        dockerfile = 'FROM x\nENTRYPOINT ["python", "/issuer/run.py"]\nCMD ["--serve"]\n'
        self.assertEqual(ci_stage0.effective_argv({}, dockerfile), ["python", "/issuer/run.py", "--serve"])
        self.assertEqual(ci_stage0.effective_argv({"command": ["--once"]}, dockerfile), ["python", "/issuer/run.py", "--once"])
        self.assertEqual(ci_stage0.effective_argv({"entrypoint": ["python", "other.py"]}, dockerfile), ["python", "other.py"])

    def test_shell_form_cmd_and_continuations_are_read(self) -> None:
        dockerfile = "FROM x\nCMD uvicorn main:app \\\n  --app-dir svc\n"
        argv = ci_stage0.effective_argv({}, dockerfile)
        self.assertEqual(argv[:2], ["sh", "-c"])
        self.assertIn("--app-dir svc", argv[2])

    def test_uvicorn_checks_module_and_app_attribute_in_app_dir(self) -> None:
        check = ci_stage0.resolve_import_check(["sh", "-c", "uvicorn main:app --app-dir svc/dir --port ${PORT:-8000}"])
        self.assertEqual(check[0], "python")
        self.assertIn("'svc/dir'", check[2])
        self.assertIn("importlib.import_module('main')", check[2])
        self.assertIn("'app'", check[2])
        python_m = ci_stage0.resolve_import_check(["python", "-m", "uvicorn", "pkg.mod:api"])
        self.assertIn("importlib.import_module('pkg.mod')", python_m[2])

    def test_module_script_shell_and_inline_entrypoints(self) -> None:
        self.assertIn("import_module('services.x.worker')", ci_stage0.resolve_import_check(["python", "-m", "services.x.worker", "--flag"])[2])
        self.assertIn("run_path('scripts/run.py'", ci_stage0.resolve_import_check(["python", "scripts/run.py"])[2])
        self.assertEqual(ci_stage0.resolve_import_check(["bash", "scripts/db_migrate.sh"]), ["bash", "-n", "scripts/db_migrate.sh"])
        self.assertIsNone(ci_stage0.resolve_import_check(["python", "-c", "print('deferred')"]))
        for unknown in (["node", "dist/index.js"], []):
            with self.assertRaises(ci_stage0.Stage0ConfigError):
                ci_stage0.resolve_import_check(unknown)

    def test_script_check_runs_dataclass_scripts_without_running_main(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            script = Path(tmpdir) / "worker.py"
            script.write_text(
                "from __future__ import annotations\nfrom dataclasses import dataclass\n\n@dataclass\nclass Job:\n    name: str = 'x'\n\n"
                "if __name__ == '__main__':\n    raise SystemExit('main must not run')\n",
                encoding="utf-8",
            )
            check = ci_stage0.resolve_import_check(["python", str(script)])
            result = subprocess.run([sys.executable, *check[1:]], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_script_check_fails_when_the_script_cannot_import(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            script = Path(tmpdir) / "broken.py"
            script.write_text("import module_that_is_not_installed\n", encoding="utf-8")
            check = ci_stage0.resolve_import_check(["python", str(script)])
            self.assertNotEqual(subprocess.run([sys.executable, *check[1:]], capture_output=True).returncode, 0)


class ImportSmokeTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("docker"), "docker compose config is needed to read docker-compose.yml")
    def test_every_compose_service_resolves_or_is_explicitly_inline(self) -> None:
        for image_id, image in ci_stage0.compose_images().items():
            dockerfile_text = (ci_stage0.ROOT / image["dockerfile"]).read_text(encoding="utf-8")
            for service, details in image["services"].items():
                with self.subTest(image=image_id, service=service):
                    argv = ci_stage0.effective_argv(details, dockerfile_text)
                    ci_stage0.resolve_import_check(argv)  # raises when the entrypoint shape is unknown

    def test_image_affected_by_dockerfile_lock_and_source_but_not_docs_or_tests(self) -> None:
        image = {"context": ".", "dockerfile": "services/telemetry/Dockerfile"}
        affected = lambda *files: ci_stage0.image_affected(image, list(files))  # noqa: E731
        self.assertTrue(affected("services/telemetry/Dockerfile"))
        self.assertTrue(affected("dependencies/locks/services-telemetry.txt"))
        self.assertTrue(affected("services/anything/module.py"))
        self.assertFalse(affected("docs/readme.md", "services/anything/test_module.py", "dependencies/locks/services-other.txt"))
        scoped = {"context": "services/research/mlflow", "dockerfile": "services/research/mlflow/Dockerfile"}
        self.assertTrue(ci_stage0.image_affected(scoped, ["services/research/mlflow/requirements.txt"]))
        self.assertFalse(ci_stage0.image_affected(scoped, ["services/telemetry/module.py"]))

    def test_dockerignored_orchestrator_sources_select_no_image_through_real_cli(self) -> None:
        """Real git diff + real compose parse + real CLI in a throwaway repo; the six paths are the OPS7248 incident shape."""
        six = [
            ".orchestrator/rewrite/test_worker_workspace.py",
            ".orchestrator/rewrite/worker_workspace.py",
            ".orchestrator/supervisor.py",
            ".orchestrator/test_supervisor.py",
            "docs/deployment/evidence/OPS-X/README.md",
            "docs/deployment/evidence/OPS-X/evidence.json",
        ]
        compose = "services:\n  api:\n    build:\n      context: .\n      dockerfile: services/api/Dockerfile\n    command: [\"python\", \"services/api/main.py\"]\n"
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            (repo / "scripts").mkdir()
            shutil.copy(Path(ci_stage0.__file__), repo / "scripts" / "ci_stage0.py")
            (repo / "services/api").mkdir(parents=True)
            (repo / "services/api/Dockerfile").write_text("FROM python:3.12\nCOPY services/api/main.py services/api/main.py\n", encoding="utf-8")
            (repo / "docker-compose.yml").write_text(compose, encoding="utf-8")
            (repo / "docker-compose.control.yml").write_text("services:\n  noop:\n    image: busybox\n", encoding="utf-8")
            (repo / ".dockerignore").write_text(".orchestrator/*\n", encoding="utf-8")
            git = lambda *a: subprocess.run(["git", "-C", tmpdir, "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True, capture_output=True, text=True).stdout.strip()  # noqa: E731
            git("init", "-q")
            git("add", "-A")
            git("commit", "-qm", "base")
            base = git("rev-parse", "HEAD")

            def plan(files: list[str], full_sweep: bool = False) -> list[str]:
                for f in files:
                    (repo / f).parent.mkdir(parents=True, exist_ok=True)
                    existing = (repo / f).read_text(encoding="utf-8") if (repo / f).exists() else ""
                    (repo / f).write_text(f"{existing}# changed {f}\n", encoding="utf-8")
                git("add", "-A")
                git("commit", "-qm", "head", "--allow-empty")
                cmd = [sys.executable, str(repo / "scripts/ci_stage0.py"), "import-smoke-plan"]
                if not full_sweep:
                    cmd += ["--base", base, "--head", git("rev-parse", "HEAD")]
                result = subprocess.run(cmd, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                git("reset", "-q", "--hard", base)
                return json.loads(result.stdout)

            self.assertEqual(plan(six), [])  # fails on the old selector: it returned every root-context image
            self.assertEqual(plan([*six, "services/api/main.py"]), ["services-api-Dockerfile"])
            self.assertEqual(plan([*six, "services/api/other.py"]), ["services-api-Dockerfile"])
            self.assertEqual(plan([*six, "services/api/Dockerfile"]), ["services-api-Dockerfile"])
            self.assertEqual(plan([*six, "docker-compose.yml"]), ["services-api-Dockerfile"])
            self.assertEqual(plan([*six, ".dockerignore"]), ["services-api-Dockerfile"])
            self.assertEqual(plan([*six, "dependencies/locks/services-api.txt"]), [])  # lock selection is by the existing rule, unchanged
            self.assertEqual(plan([], full_sweep=True), ["services-api-Dockerfile"])
        # the unit rule: a Dockerfile/command that really names a .orchestrator path keeps it selected
        named = {"context": ".", "dockerfile": "services/telemetry/Dockerfile", "services": {"x": {"entrypoint": None, "command": ["python", ".orchestrator/tool.py"]}}}
        self.assertTrue(ci_stage0.image_affected(named, [".orchestrator/tool.py"]))
        self.assertFalse(ci_stage0.image_affected({"context": ".", "dockerfile": "services/telemetry/Dockerfile"}, [".orchestrator/supervisor.py"]))

    def test_image_affected_by_compose_file_dockerignore_and_service_command_scripts(self) -> None:
        image = {
            "context": ".",
            "dockerfile": "services/telemetry/Dockerfile",
            "compose": ci_stage0.ROOT / "docker-compose.control.yml",
            "services": {"api": {"entrypoint": None, "command": ["bash", "scripts/db_migrate.sh"]}},
        }
        affected = lambda *files: ci_stage0.image_affected(image, list(files))  # noqa: E731
        self.assertTrue(affected("docker-compose.control.yml"))
        self.assertTrue(affected(".dockerignore"))
        self.assertTrue(affected("scripts/db_migrate.sh"))
        self.assertFalse(affected("docker-compose.yml", "scripts/other.sh"))
        self.assertTrue(ci_stage0.image_affected({**image, "context": "services/telemetry"}, ["services/telemetry/.dockerignore"]))

    def test_compose_images_include_control_compose_images_and_record_their_compose_file(self) -> None:
        def fake_details(path: Path) -> dict[str, dict[str, Any]]:
            name = "feedback" if path.name == "docker-compose.control.yml" else "api"
            dockerfile = "services/feedback/Dockerfile" if name == "feedback" else "services/api/Dockerfile"
            return {name: {"context": ".", "dockerfile": dockerfile, "args": [], "environment": {}, "entrypoint": None, "command": None}}

        with mock.patch("ci_stage0.parse_compose_services_details", side_effect=fake_details):
            images = ci_stage0.compose_images()
        self.assertEqual(images["services-feedback-Dockerfile"]["compose"].name, "docker-compose.control.yml")
        self.assertEqual(images["services-api-Dockerfile"]["compose"].name, "docker-compose.yml")

    def test_run_import_smoke_reports_each_service_and_failures(self) -> None:
        image = {
            "dockerfile": "services/telemetry/Dockerfile",
            "context": ".",
            "args": ["A=b"],
            "services": {
                "api": {"command": None, "environment": {}},
                "worker": {"command": ["python", "-m", "services.telemetry.worker"], "environment": {"MODE": "dev"}},
                "inline": {"command": ["python", "-c", "print(1)"], "environment": {}},
            },
        }

        def fake_run(command: str) -> None:
            if "services.telemetry.worker" in command:
                raise subprocess.CalledProcessError(3, command)

        with mock.patch("ci_stage0.run_shell_command", side_effect=fake_run) as run:
            results = ci_stage0.run_import_smoke("services-telemetry-Dockerfile", image, "sha1")
        self.assertEqual(results["api"], "passed")
        self.assertEqual(results["worker"], "failed: exit 3")
        self.assertTrue(results["inline"].startswith("skipped"))
        self.assertIn("--build-arg A=b", run.call_args_list[0].args[0])
        self.assertIn("--entrypoint python pantheon-import-smoke/services-telemetry-dockerfile:sha1", run.call_args_list[1].args[0])
        self.assertIn("--env MODE=dev", run.call_args_list[2].args[0])

    def test_run_import_smoke_starts_compose_postgres_for_services_that_connect_on_import(self) -> None:
        image = {
            "dockerfile": "services/telemetry/Dockerfile",
            "context": ".",
            "args": [],
            "services": {"api": {"command": None, "environment": {"DSN": "postgresql://u:p@postgres:5432/db"}}},
        }
        with mock.patch("ci_stage0.run_shell_command") as run, mock.patch("ci_stage0.subprocess.run") as down:
            ci_stage0.run_import_smoke("img", image, "sha1")
        commands = [call.args[0] for call in run.call_args_list]
        self.assertTrue(any("up --detach --wait postgres" in command for command in commands))
        self.assertIn("--network pantheon-import-smoke-img_default", commands[-1])
        self.assertIn("down", down.call_args.args[0])


def _parse_workflow_yaml_stdlib(text: str) -> dict:
    """Parse the subset of GitHub Actions workflow YAML needed by trigger/job contract guards.

    Uses PyYAML when installed; falls back to a deterministic stdlib parser so
    `python3 -m unittest scripts/test_ci_stage0.py` works without extra packages.
    """
    try:
        import yaml  # type: ignore

        doc = yaml.safe_load(text)
        return doc if isinstance(doc, dict) else {}
    except ImportError:
        pass

    on_block: dict = {}
    jobs_block: dict = {}
    section: str | None = None
    on_sub: str | None = None
    in_pr_branches = False
    cur_job: str | None = None
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0:
            in_pr_branches = False
            on_sub = None
            cur_job = None
            if stripped.startswith("on:"):
                section = "on"
            elif stripped.startswith("jobs:"):
                section = "jobs"
            else:
                section = None
            continue
        if section == "on":
            if indent == 2 and stripped.endswith(":"):
                on_sub = stripped[:-1].strip()
                in_pr_branches = False
                if on_sub == "pull_request":
                    on_block.setdefault("pull_request", {"branches": []})
                elif on_sub == "push":
                    on_block.setdefault("push", {"branches": []})
                elif on_sub == "schedule":
                    on_block.setdefault("schedule", [])
                elif on_sub == "workflow_dispatch":
                    on_block.setdefault("workflow_dispatch", {})
            elif on_sub in ("pull_request", "push") and indent == 4 and stripped == "branches:":
                in_pr_branches = True
            elif on_sub in ("pull_request", "push") and in_pr_branches and indent == 6 and stripped.startswith("- "):
                val = stripped[2:].strip().strip("'\"")
                on_block[on_sub]["branches"].append(val)
            elif on_sub == "schedule" and indent == 4 and stripped.startswith("- cron:"):
                val = stripped.split(":", 1)[1].strip().strip("'\"")
                on_block["schedule"].append({"cron": val})
        elif section == "jobs":
            if indent == 2 and stripped.endswith(":"):
                cur_job = stripped[:-1].strip()
                jobs_block[cur_job] = {}
            elif cur_job and indent == 4:
                for key in ("name", "runs-on", "if"):
                    if stripped.startswith(f"{key}:"):
                        val = stripped.split(":", 1)[1].strip().strip("'\"")
                        jobs_block[cur_job][key] = val
                        break
    return {"on": on_block, "jobs": jobs_block}


def _workflow_triggers(doc: dict) -> dict:
    # PyYAML 1.1 parses bare `on:` as boolean True.
    triggers = doc.get("on")
    if triggers is None:
        triggers = doc.get(True)
    return triggers if isinstance(triggers, dict) else {}


def _assert_stage0_workflow_contract(doc: dict) -> None:
    triggers = _workflow_triggers(doc)
    pr_branches = list((triggers.get("pull_request") or {}).get("branches") or [])
    if "dev" in pr_branches:
        raise AssertionError("stage-0-ci.yml must not run on dev pull_request pushes")
    for branch in ("backend-dev-publish-20260429", "master", "main"):
        if branch not in pr_branches:
            raise AssertionError(f"stage-0-ci.yml lost non-dev pull_request branch: {branch}")

    schedules = list(triggers.get("schedule") or [])
    push_branches = list((triggers.get("push") or {}).get("branches") or [])
    if not schedules and "dev" not in push_branches:
        raise AssertionError(
            "stage-0-ci.yml jobs moved off dev pull requests must retain a schedule or dev push trigger"
        )
    if "workflow_dispatch" not in triggers:
        raise AssertionError("stage-0-ci.yml must keep workflow_dispatch for promote PRs and probes")

    jobs = doc.get("jobs") or {}
    for job_id in ("discover", "baseline", "import-smoke-plan", "image-import-smoke"):
        if job_id not in jobs:
            raise AssertionError(f"stage-0-ci.yml missing job {job_id}")
        job = jobs[job_id]
        cond = str(job.get("if") or "")
        if "github.event_name == 'pull_request'" in cond and "schedule" not in cond:
            raise AssertionError(f"stage-0-ci.yml job {job_id} excludes schedule trigger: {cond}")
    for job_id, job in jobs.items():
        runs_on = str(job.get("runs-on") or "")
        if "self-hosted" in runs_on:
            raise AssertionError(f"stage-0-ci.yml job {job_id} must not use self-hosted runner")


class Stage0WorkflowTriggerContractTests(unittest.TestCase):
    STAGE0_WORKFLOW = ci_stage0.ROOT / ".github" / "workflows" / "stage-0-ci.yml"
    BRANCH_CI_WORKFLOW = ci_stage0.ROOT / ".github" / "workflows" / "branch-ci.yml"

    def test_stage0_workflow_moved_off_dev_pr_and_keeps_schedule_and_dispatch(self) -> None:
        doc = _parse_workflow_yaml_stdlib(self.STAGE0_WORKFLOW.read_text(encoding="utf-8"))
        _assert_stage0_workflow_contract(doc)
        triggers = _workflow_triggers(doc)
        crons = [entry.get("cron") for entry in triggers.get("schedule") or []]
        self.assertEqual(crons, ["17 3 * * *"])

    def test_stage0_contract_fails_when_schedule_and_dev_push_both_removed(self) -> None:
        doc = _parse_workflow_yaml_stdlib(self.STAGE0_WORKFLOW.read_text(encoding="utf-8"))
        triggers = _workflow_triggers(doc)
        mutated = {
            "on": {k: v for k, v in triggers.items() if k != "schedule"},
            "jobs": dict(doc["jobs"]),
        }
        with self.assertRaisesRegex(AssertionError, "schedule or dev push"):
            _assert_stage0_workflow_contract(mutated)

    def test_stage0_contract_fails_when_job_excludes_schedule(self) -> None:
        doc = _parse_workflow_yaml_stdlib(self.STAGE0_WORKFLOW.read_text(encoding="utf-8"))
        triggers = _workflow_triggers(doc)
        jobs = {k: dict(v) for k, v in doc["jobs"].items()}
        jobs["import-smoke-plan"]["if"] = "github.event_name == 'pull_request'"
        with self.assertRaisesRegex(AssertionError, "excludes schedule"):
            _assert_stage0_workflow_contract({"on": triggers, "jobs": jobs})

    def test_branch_ci_keeps_all_required_dev_checks_on_dev_pull_requests(self) -> None:
        doc = _parse_workflow_yaml_stdlib(self.BRANCH_CI_WORKFLOW.read_text(encoding="utf-8"))
        triggers = _workflow_triggers(doc)
        dispatch_inputs = (triggers.get("workflow_dispatch") or {}).get("inputs") or {}
        self.assertIn("expected_head_sha", dispatch_inputs)
        self.assertIn("pr_number", dispatch_inputs)
        self.assertIn("dev", (triggers.get("push") or {}).get("branches") or [])
        names_by_id = {jid: str(job.get("name") or "") for jid, job in (doc.get("jobs") or {}).items()}
        required_check_names = {
            "Commit trailers",
            "Runtime mirror guard",
            "Smoke acceptance",
            "Service suites",
        }
        self.assertTrue(required_check_names.issubset(set(names_by_id.values())))

    def test_nightly_status_job_has_least_privilege_permissions_and_schedule_dev_guard(self) -> None:
        text = self.STAGE0_WORKFLOW.read_text(encoding="utf-8")
        doc = _parse_workflow_yaml_stdlib(text)
        jobs = doc.get("jobs") or {}
        self.assertIn("nightly-status", jobs)
        nightly = jobs["nightly-status"]
        cond = str(nightly.get("if") or "")
        self.assertIn("always()", cond)
        self.assertIn("github.event_name == 'schedule'", cond)
        self.assertIn("github.ref == 'refs/heads/dev'", cond)
        self.assertEqual(nightly.get("runs-on"), "ubuntu-latest")

        # Verify `issues: write` appears only once in the entire workflow and only under nightly-status.
        issues_write_lines = [ln.strip() for ln in text.splitlines() if ln.strip() == "issues: write"]
        self.assertEqual(issues_write_lines, ["issues: write"])
        nightly_block = text.split("\n  nightly-status:\n", 1)[1]
        self.assertIn("issues: write", nightly_block)
        self.assertNotIn("issues: write", text.split("\n  nightly-status:\n", 1)[0])

    def test_research_base_build_context_matches_compose_root_and_other_builds_unchanged(self) -> None:
        config = ci_stage0.load_config()
        by_id = {target["id"]: target for target in config["targets"]}
        self.assertEqual(by_id["research-base"]["build"]["context"], ".")
        self.assertEqual(by_id["research-base"]["build"]["dockerfile"], "services/research/Dockerfile")
        for target_id in ("persona", "bff", "cron", "governance-api"):
            setup = by_id[target_id]["verify"]["setup"]
            self.assertTrue(any("dependencies/locks/" in cmd for cmd in setup), target_id)
            self.assertTrue(
                any("dependencies/locks/root-tests.txt" in cmd for cmd in setup),
                target_id,
            )


class NightlyStage0IssueReportingTests(unittest.TestCase):
    REAL_RUN_URL = "https://github.com/ajoe734/pantheon/actions/runs/46747642442"
    REAL_HEAD_SHA = "e5cdd342124bcc2928c28eba8b0b8d94007c5204"
    REAL_FAILED_NEEDS = {
        "discover": {"result": "success"},
        "baseline": {"result": "success"},
        "changed-verify": {"result": "failure"},
        "changed-build-dry-run": {"result": "failure"},
        "import-smoke-plan": {"result": "success"},
        "image-import-smoke": {"result": "success"},
    }
    REAL_PASSING_NEEDS = {
        "discover": {"result": "success"},
        "baseline": {"result": "success"},
        "changed-verify": {"result": "success"},
        "changed-build-dry-run": {"result": "success"},
        "import-smoke-plan": {"result": "success"},
        "image-import-smoke": {"result": "success"},
    }
    REAL_FAILED_JOBS = [
        {"name": "Discover changed stage-0 targets", "conclusion": "success"},
        {"name": "Run baseline stage-0 gate", "conclusion": "success"},
        {"name": "Verify changed services (persona)", "conclusion": "failure"},
        {"name": "Docker build dry run (research-base)", "conclusion": "failure"},
        {"name": "Verify changed services (cron)", "conclusion": "failure"},
        {"name": "Verify changed services (bff)", "conclusion": "failure"},
        {"name": "Verify changed services (governance-api)", "conclusion": "failure"},
        {"name": "Import smoke services-research-Dockerfile", "conclusion": "success"},
        {"name": "Report nightly stage-0 status", "conclusion": None},
    ]

    def test_fail_with_no_open_issue_opens_one_labelled_issue(self) -> None:
        decision = ci_stage0.decide_nightly_issue_action(
            event_name="schedule",
            ref="refs/heads/dev",
            needs_results=self.REAL_FAILED_NEEDS,
            open_issues=[],
            run_url=self.REAL_RUN_URL,
            head_sha=self.REAL_HEAD_SHA,
            run_jobs=self.REAL_FAILED_JOBS,
        )
        self.assertEqual(decision["action"], "open")
        self.assertEqual(decision["labels"], ["ci:nightly-stage0"])
        self.assertEqual(decision["conclusion"], "failure")
        self.assertEqual(
            decision["failing_jobs"],
            [
                "Verify changed services (persona)",
                "Docker build dry run (research-base)",
                "Verify changed services (cron)",
                "Verify changed services (bff)",
                "Verify changed services (governance-api)",
            ],
        )
        self.assertIn(self.REAL_RUN_URL, decision["body"])
        self.assertIn("Verify changed services (persona)", decision["body"])
        self.assertIn("Docker build dry run (research-base)", decision["body"])

    def test_cancelled_scheduled_run_with_no_open_issue_opens_issue(self) -> None:
        decision = ci_stage0.decide_nightly_issue_action(
            event_name="schedule",
            ref="refs/heads/dev",
            needs_results={
                "discover": {"result": "success"},
                "baseline": {"result": "cancelled"},
                "changed-verify": {"result": "skipped"},
                "changed-build-dry-run": {"result": "skipped"},
                "import-smoke-plan": {"result": "success"},
                "image-import-smoke": {"result": "cancelled"},
            },
            open_issues=[],
            run_url=self.REAL_RUN_URL,
            head_sha=self.REAL_HEAD_SHA,
            run_jobs=[
                {"name": "Run baseline stage-0 gate", "conclusion": "cancelled"},
                {"name": "Import smoke services-research-Dockerfile", "conclusion": "cancelled"},
            ],
        )
        self.assertEqual(decision["action"], "open")
        self.assertEqual(decision["conclusion"], "cancelled")
        self.assertEqual(
            decision["failing_jobs"],
            ["Run baseline stage-0 gate", "Import smoke services-research-Dockerfile"],
        )

    def test_fail_with_open_issue_comments_on_existing_issue(self) -> None:
        decision = ci_stage0.decide_nightly_issue_action(
            event_name="schedule",
            ref="refs/heads/dev",
            needs_results=self.REAL_FAILED_NEEDS,
            open_issues=[
                {"number": 9001, "state": "open", "title": "Nightly Stage 0 CI on dev is failing"},
            ],
            run_url=self.REAL_RUN_URL,
            head_sha=self.REAL_HEAD_SHA,
            run_jobs=self.REAL_FAILED_JOBS,
        )
        self.assertEqual(decision["action"], "comment")
        self.assertEqual(decision["issue_number"], 9001)
        self.assertIn(self.REAL_RUN_URL, decision["body"])
        self.assertIn("Verify changed services (bff)", decision["body"])

    def test_pass_with_open_issue_closes_existing_issue(self) -> None:
        passing_url = "https://github.com/ajoe734/pantheon/actions/runs/46999999999"
        decision = ci_stage0.decide_nightly_issue_action(
            event_name="schedule",
            ref="refs/heads/dev",
            needs_results=self.REAL_PASSING_NEEDS,
            open_issues=[
                {"number": 9001, "state": "open", "title": "Nightly Stage 0 CI on dev is failing"},
            ],
            run_url=passing_url,
            head_sha="b18db15c80000000000000000000000000000000",
            run_jobs=[
                {"name": "Discover changed stage-0 targets", "conclusion": "success"},
                {"name": "Run baseline stage-0 gate", "conclusion": "success"},
            ],
        )
        self.assertEqual(decision["action"], "close")
        self.assertEqual(decision["issue_number"], 9001)
        self.assertEqual(decision["issue_numbers"], [9001])
        self.assertEqual(decision["conclusion"], "success")
        self.assertIn(passing_url, decision["body"])

    def test_pass_with_no_open_issue_is_noop(self) -> None:
        decision = ci_stage0.decide_nightly_issue_action(
            event_name="schedule",
            ref="refs/heads/dev",
            needs_results=self.REAL_PASSING_NEEDS,
            open_issues=[],
            run_url=self.REAL_RUN_URL,
            head_sha=self.REAL_HEAD_SHA,
        )
        self.assertEqual(decision["action"], "noop")
        self.assertEqual(decision["reason"], "scheduled_run_passed_no_open_issue")

    def test_non_scheduled_events_and_non_dev_refs_never_touch_issues(self) -> None:
        for event_name, ref in (
            ("pull_request", "refs/pull/8198/merge"),
            ("workflow_dispatch", "refs/heads/dev"),
            ("workflow_dispatch", "refs/heads/task/CI-STAGE0-NIGHTLY-GREEN-VISIBLE-20261202"),
            ("push", "refs/heads/dev"),
            ("schedule", "refs/heads/master"),
        ):
            with self.subTest(event_name=event_name, ref=ref):
                decision = ci_stage0.decide_nightly_issue_action(
                    event_name=event_name,
                    ref=ref,
                    needs_results=self.REAL_FAILED_NEEDS,
                    open_issues=[{"number": 9001, "state": "open"}],
                    run_url=self.REAL_RUN_URL,
                    head_sha=self.REAL_HEAD_SHA,
                    run_jobs=self.REAL_FAILED_JOBS,
                )
                self.assertEqual(decision["action"], "noop")
                self.assertEqual(decision["reason"], "non_scheduled_or_non_dev")

    def test_cli_non_scheduled_event_makes_zero_github_api_calls(self) -> None:
        for event_name, ref in (
            ("workflow_dispatch", "refs/heads/dev"),
            ("pull_request", "refs/pull/8417/merge"),
            ("schedule", "refs/heads/master"),
        ):
            with self.subTest(event_name=event_name, ref=ref):
                args = SimpleNamespace(
                    event_name=event_name,
                    ref=ref,
                    repository="ajoe734/pantheon",
                    run_id="46747642442",
                    head_sha=self.REAL_HEAD_SHA,
                    server_url="https://github.com",
                    api_url="https://api.github.com",
                    run_url="",
                    needs_json=json.dumps(self.REAL_FAILED_NEEDS),
                    label="ci:nightly-stage0",
                    token="fake-token",
                    dry_run=False,
                )
                with mock.patch("ci_stage0._github_api_request") as api_req:
                    rc = ci_stage0.cmd_report_nightly_status(args)
                self.assertEqual(rc, 0)
                api_req.assert_not_called()

    def _make_cli_args(
        self,
        *,
        run_id: str = "46747642442",
        needs: dict | None = None,
        head_sha: str | None = None,
    ) -> SimpleNamespace:
        return SimpleNamespace(
            event_name="schedule",
            ref="refs/heads/dev",
            repository="ajoe734/pantheon",
            run_id=run_id,
            head_sha=self.REAL_HEAD_SHA if head_sha is None else head_sha,
            server_url="https://github.com",
            api_url="https://api.github.com",
            run_url="",
            needs_json=json.dumps(self.REAL_FAILED_NEEDS if needs is None else needs),
            label="ci:nightly-stage0",
            token="fake-token",
            dry_run=False,
        )

    def test_cli_scheduled_fail_and_recover_use_mocked_api_only(self) -> None:
        args = self._make_cli_args()
        calls: list[tuple[str, str, dict | None]] = []

        def fake_api(method: str, url: str, token: str, payload=None):
            calls.append((method, url, payload))
            if method == "GET" and "/actions/runs/" in url:
                return {"jobs": self.REAL_FAILED_JOBS}
            if method == "GET" and "/issues?" in url:
                return []
            if method == "GET" and "/labels/ci%3Anightly-stage0" in url:
                return {"name": "ci:nightly-stage0"}
            if method == "POST" and url.endswith("/issues"):
                return {"number": 9123, "html_url": "https://github.com/ajoe734/pantheon/issues/9123"}
            raise AssertionError(f"Unexpected call: {method} {url}")

        with mock.patch("ci_stage0._github_api_request", side_effect=fake_api):
            self.assertEqual(ci_stage0.cmd_report_nightly_status(args), 0)

        post_calls = [c for c in calls if c[0] == "POST"]
        self.assertEqual(len(post_calls), 1)
        self.assertEqual(post_calls[0][2]["labels"], ["ci:nightly-stage0"])
        self.assertIn("Verify changed services (persona)", post_calls[0][2]["body"])
        self.assertIn("<!-- pantheon-stage0-run-id:46747642442 -->", post_calls[0][2]["body"])

    def test_cli_open_provisions_missing_label_on_404_and_handles_422_race(self) -> None:
        for post_label_422 in (False, True):
            with self.subTest(post_label_422=post_label_422):
                args = self._make_cli_args()
                calls: list[tuple[str, str, dict | None]] = []

                def fake_api(method: str, url: str, token: str, payload=None):
                    calls.append((method, url, payload))
                    if method == "GET" and "/actions/runs/" in url:
                        return {"jobs": self.REAL_FAILED_JOBS}
                    if method == "GET" and "/issues?" in url:
                        return []
                    if method == "GET" and "/labels/ci%3Anightly-stage0" in url:
                        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
                    if method == "POST" and url.endswith("/labels"):
                        if post_label_422:
                            raise urllib.error.HTTPError(url, 422, "Unprocessable Entity", {}, None)
                        return {"name": "ci:nightly-stage0"}
                    if method == "POST" and url.endswith("/issues"):
                        return {"number": 9124, "html_url": "https://github.com/ajoe734/pantheon/issues/9124"}
                    raise AssertionError(f"Unexpected call: {method} {url}")

                with mock.patch("ci_stage0._github_api_request", side_effect=fake_api):
                    self.assertEqual(ci_stage0.cmd_report_nightly_status(args), 0)

                label_posts = [c for c in calls if c[0] == "POST" and c[1].endswith("/labels")]
                issue_posts = [c for c in calls if c[0] == "POST" and c[1].endswith("/issues")]
                self.assertEqual(len(label_posts), 1)
                self.assertEqual(label_posts[0][2]["name"], "ci:nightly-stage0")
                self.assertEqual(len(issue_posts), 1)

    def test_cli_retry_same_run_id_with_open_issue_emits_at_most_one_comment(self) -> None:
        args = self._make_cli_args(run_id="46747642442")
        calls: list[tuple[str, str, dict | None]] = []
        comments: list[dict] = [
            {
                "id": 500,
                "body": f"Operator note: investigating {self.REAL_RUN_URL}",
            }
        ]
        current_jobs = list(self.REAL_FAILED_JOBS)

        def fake_api(method: str, url: str, token: str, payload=None):
            calls.append((method, url, payload))
            if method == "GET" and "/actions/runs/" in url:
                return {"jobs": current_jobs}
            if method == "GET" and "/issues?" in url:
                return [
                    {
                        "number": 9001,
                        "state": "open",
                        "title": "Nightly Stage 0 CI on dev is failing",
                        "body": "Earlier night failure\n<!-- pantheon-stage0-run-id:46000000000 -->\n",
                    }
                ]
            if method == "GET" and "/issues/9001/comments" in url:
                return list(comments)
            if method == "POST" and url.endswith("/issues/9001/comments"):
                created = {
                    "id": 500 + len(comments),
                    "body": payload["body"],
                    "html_url": "https://github.com/ajoe734/pantheon/issues/9001#issuecomment-501",
                }
                comments.append(created)
                return created
            if method == "PATCH" and url.endswith("/issues/comments/501"):
                comments[1]["body"] = payload["body"]
                return comments[1]
            raise AssertionError(f"Unexpected call: {method} {url}")

        with mock.patch("ci_stage0._github_api_request", side_effect=fake_api):
            self.assertEqual(ci_stage0.cmd_report_nightly_status(args), 0)
            self.assertEqual(ci_stage0.cmd_report_nightly_status(args), 0)

        comment_posts = [c for c in calls if c[0] == "POST" and c[1].endswith("/comments")]
        comment_patches = [c for c in calls if c[0] == "PATCH" and "/issues/comments/" in c[1]]
        self.assertEqual(len(comment_posts), 1)
        self.assertEqual(len(comment_patches), 0)
        self.assertEqual(len(comments), 2)
        self.assertEqual(comments[0]["id"], 500)

        # Retry with a changed set of failing jobs updates the same bot comment in place (still 1 POST).
        current_jobs = [
            {"name": "Verify changed services (bff)", "conclusion": "failure"},
        ]
        with mock.patch("ci_stage0._github_api_request", side_effect=fake_api):
            self.assertEqual(ci_stage0.cmd_report_nightly_status(args), 0)

        comment_posts = [c for c in calls if c[0] == "POST" and c[1].endswith("/comments")]
        comment_patches = [c for c in calls if c[0] == "PATCH" and "/issues/comments/" in c[1]]
        self.assertEqual(len(comment_posts), 1)
        self.assertEqual(len(comment_patches), 1)
        self.assertIn("Verify changed services (bff)", comments[1]["body"])
        self.assertNotIn("Verify changed services (persona)", comments[1]["body"])
        self.assertIn("Operator note", comments[0]["body"])

    def test_cli_retry_same_run_id_after_opening_issue_updates_issue_without_commenting(self) -> None:
        args = self._make_cli_args(run_id="46747642442")
        calls: list[tuple[str, str, dict | None]] = []
        issues: list[dict] = []
        current_jobs = list(self.REAL_FAILED_JOBS)

        def fake_api(method: str, url: str, token: str, payload=None):
            calls.append((method, url, payload))
            if method == "GET" and "/actions/runs/" in url:
                return {"jobs": current_jobs}
            if method == "GET" and "/issues?" in url:
                return list(issues)
            if method == "GET" and "/labels/ci%3Anightly-stage0" in url:
                return {"name": "ci:nightly-stage0"}
            if method == "GET" and "/issues/9001/comments" in url:
                return []
            if method == "POST" and url.endswith("/issues"):
                created = {
                    "number": 9001,
                    "state": "open",
                    "title": payload["title"],
                    "body": payload["body"],
                    "html_url": "https://github.com/ajoe734/pantheon/issues/9001",
                }
                issues.append(created)
                return created
            if method == "PATCH" and url.endswith("/issues/9001"):
                issues[0]["body"] = payload["body"]
                return issues[0]
            raise AssertionError(f"Unexpected call: {method} {url}")

        with mock.patch("ci_stage0._github_api_request", side_effect=fake_api):
            self.assertEqual(ci_stage0.cmd_report_nightly_status(args), 0)
            # Identical retry: noop, zero comments, zero issue PATCHes.
            self.assertEqual(ci_stage0.cmd_report_nightly_status(args), 0)
            # Retry with different failing jobs: PATCH issue body, still zero comments.
            current_jobs = [{"name": "Verify changed services (cron)", "conclusion": "failure"}]
            self.assertEqual(ci_stage0.cmd_report_nightly_status(args), 0)

        self.assertEqual([c for c in calls if "/comments" in c[1] and c[0] == "POST"], [])
        issue_posts = [c for c in calls if c[0] == "POST" and c[1].endswith("/issues")]
        issue_patches = [c for c in calls if c[0] == "PATCH" and c[1].endswith("/issues/9001")]
        self.assertEqual(len(issue_posts), 1)
        self.assertEqual(len(issue_patches), 1)
        self.assertIn("Verify changed services (cron)", issues[0]["body"])

    def test_cli_retry_fail_then_pass_same_run_id_reuses_comment_and_closes(self) -> None:
        fail_args = self._make_cli_args(run_id="46747642442", needs=self.REAL_FAILED_NEEDS)
        pass_args = self._make_cli_args(run_id="46747642442", needs=self.REAL_PASSING_NEEDS)
        calls: list[tuple[str, str, dict | None]] = []
        comments: list[dict] = []
        issue_state = {"state": "open"}
        current_jobs = list(self.REAL_FAILED_JOBS)

        def fake_api(method: str, url: str, token: str, payload=None):
            calls.append((method, url, payload))
            if method == "GET" and "/actions/runs/" in url:
                return {"jobs": current_jobs}
            if method == "GET" and "/issues?" in url:
                if issue_state["state"] == "open":
                    return [{"number": 9001, "state": "open", "body": "earlier run"}]
                return []
            if method == "GET" and "/issues/9001/comments" in url:
                return list(comments)
            if method == "POST" and url.endswith("/issues/9001/comments"):
                created = {"id": 701, "body": payload["body"], "html_url": "https://example/701"}
                comments.append(created)
                return created
            if method == "PATCH" and url.endswith("/issues/comments/701"):
                comments[0]["body"] = payload["body"]
                return comments[0]
            if method == "PATCH" and url.endswith("/issues/9001"):
                issue_state["state"] = payload["state"]
                return {"number": 9001, "state": payload["state"]}
            raise AssertionError(f"Unexpected call: {method} {url}")

        with mock.patch("ci_stage0._github_api_request", side_effect=fake_api):
            self.assertEqual(ci_stage0.cmd_report_nightly_status(fail_args), 0)
            current_jobs = [{"name": "Run baseline stage-0 gate", "conclusion": "success"}]
            self.assertEqual(ci_stage0.cmd_report_nightly_status(pass_args), 0)

        comment_posts = [c for c in calls if c[0] == "POST" and c[1].endswith("/comments")]
        comment_patches = [c for c in calls if c[0] == "PATCH" and c[1].endswith("/issues/comments/701")]
        issue_closes = [c for c in calls if c[0] == "PATCH" and c[1].endswith("/issues/9001")]
        self.assertEqual(len(comment_posts), 1)
        self.assertEqual(len(comment_patches), 1)
        self.assertEqual(len(issue_closes), 1)
        self.assertEqual(issue_state["state"], "closed")
        self.assertIn("passed every job", comments[0]["body"])

    def test_cli_recovery_with_duplicate_open_issues_bounds_to_one_comment(self) -> None:
        args = self._make_cli_args(run_id="46999999999", needs=self.REAL_PASSING_NEEDS)
        calls: list[tuple[str, str, dict | None]] = []

        def fake_api(method: str, url: str, token: str, payload=None):
            calls.append((method, url, payload))
            if method == "GET" and "/actions/runs/" in url:
                return {"jobs": [{"name": "Run baseline stage-0 gate", "conclusion": "success"}]}
            if method == "GET" and "/issues?" in url:
                return [
                    {"number": 9002, "state": "open", "body": "duplicate"},
                    {"number": 9001, "state": "open", "body": "primary"},
                ]
            if method == "GET" and ("/issues/9001/comments" in url or "/issues/9002/comments" in url):
                return []
            if method == "POST" and url.endswith("/issues/9001/comments"):
                return {"id": 801, "body": payload["body"], "html_url": "https://example/801"}
            if method == "PATCH" and url.endswith(("/issues/9001", "/issues/9002")):
                return {"state": "closed"}
            raise AssertionError(f"Unexpected call: {method} {url}")

        with mock.patch("ci_stage0._github_api_request", side_effect=fake_api):
            self.assertEqual(ci_stage0.cmd_report_nightly_status(args), 0)

        comment_posts = [c for c in calls if c[0] == "POST" and c[1].endswith("/comments")]
        issue_closes = [c for c in calls if c[0] == "PATCH" and "/issues/900" in c[1]]
        self.assertEqual(len(comment_posts), 1)
        self.assertTrue(comment_posts[0][1].endswith("/issues/9001/comments"))
        self.assertIn("#9002", comment_posts[0][2]["body"])
        self.assertIn("<!-- pantheon-stage0-run-id:46999999999 -->", comment_posts[0][2]["body"])
        self.assertEqual(
            sorted(c[1].rsplit("/", 1)[-1] for c in issue_closes),
            ["9001", "9002"],
        )
        for _, _, payload in issue_closes:
            self.assertEqual(payload, {"state": "closed", "state_reason": "completed"})

    def test_cli_issue_rollover_deduplicates_reruns_across_closed_and_new_issues(self) -> None:
        issues: dict[int, dict] = {}
        comments: dict[int, list[dict]] = {}
        comment_by_id: dict[int, dict] = {}
        comment_posts_by_run: dict[str, int] = {}
        issue_posts: list[dict] = []
        comment_patches: list[tuple[int, str]] = []
        issue_body_patches: list[int] = []
        issue_list_states: list[str] = []
        next_comment_id = 10001

        run_jobs_map: dict[str, list[dict]] = {
            "47000000001": [{"name": "Run baseline stage-0 gate", "conclusion": "failure"}],
            "47000000002": [{"name": "Verify changed services (bff)", "conclusion": "failure"}],
            "47000000003": [{"name": "Run baseline stage-0 gate", "conclusion": "success"}],
            "47000000004": [{"name": "Verify changed services (cron)", "conclusion": "failure"}],
            "47000000005": [{"name": "Verify changed services (persona)", "conclusion": "failure"}],
            "47000000006": [{"name": "Run baseline stage-0 gate", "conclusion": "success"}],
        }

        def fake_api(method: str, url: str, token: str, payload=None):
            nonlocal next_comment_id
            parsed = urllib.parse.urlparse(url)
            path = parsed.path
            query = urllib.parse.parse_qs(parsed.query)
            if method == "GET" and "/actions/runs/" in path:
                rid = path.split("/actions/runs/")[1].split("/")[0]
                return {"jobs": list(run_jobs_map[rid])}
            if method == "GET" and path.endswith("/labels/ci%3Anightly-stage0"):
                return {"name": "ci:nightly-stage0"}
            if path.endswith("/issues"):
                if method == "GET":
                    state = (query.get("state") or ["open"])[0]
                    issue_list_states.append(state)
                    page = int((query.get("page") or ["1"])[0])
                    if page > 1:
                        return []
                    return [
                        {**issue, "comments": len(comments[num])}
                        for num, issue in sorted(issues.items(), reverse=True)
                        if state == "all" or issue["state"] == state
                    ]
                if method == "POST":
                    number = 9001 + len(issues)
                    created = {
                        "number": number,
                        "state": "open",
                        "title": payload["title"],
                        "body": payload["body"],
                        "labels": list(payload["labels"]),
                        "html_url": f"https://github.com/ajoe734/pantheon/issues/{number}",
                    }
                    issues[number] = created
                    comments[number] = []
                    issue_posts.append(created)
                    return dict(created)
            if "/issues/" in path and path.endswith("/comments"):
                number = int(path.split("/issues/")[1].split("/")[0])
                if method == "GET":
                    return [dict(item) for item in comments[number]]
                if method == "POST":
                    cid = next_comment_id
                    next_comment_id += 1
                    created = {
                        "id": cid,
                        "body": payload["body"],
                        "issue_url": f"https://api.github.com/repos/ajoe734/pantheon/issues/{number}",
                        "html_url": f"https://github.com/ajoe734/pantheon/issues/{number}#issuecomment-{cid}",
                    }
                    comments[number].append(created)
                    comment_by_id[cid] = created
                    marker = re.search(r"pantheon-stage0-run-id:(\d+)", payload["body"])
                    self.assertIsNotNone(marker)
                    comment_posts_by_run[marker.group(1)] = comment_posts_by_run.get(marker.group(1), 0) + 1
                    return dict(created)
            if method == "PATCH" and "/issues/comments/" in path:
                cid = int(path.rsplit("/", 1)[-1])
                comment_by_id[cid]["body"] = payload["body"]
                comment_patches.append((cid, payload["body"]))
                return dict(comment_by_id[cid])
            if method == "PATCH" and "/issues/" in path:
                number = int(path.rsplit("/", 1)[-1])
                if "body" in payload:
                    issue_body_patches.append(number)
                issues[number].update(payload)
                return dict(issues[number])
            raise AssertionError(f"Unexpected call: {method} {url}")

        def run_cli(run_id: str, *, failed: bool) -> dict:
            args = self._make_cli_args(
                run_id=run_id,
                needs=self.REAL_FAILED_NEEDS if failed else self.REAL_PASSING_NEEDS,
            )
            buf = io.StringIO()
            with mock.patch("ci_stage0._github_api_request", side_effect=fake_api):
                with contextlib.redirect_stdout(buf):
                    rc = ci_stage0.cmd_report_nightly_status(args)
            self.assertEqual(rc, 0)
            open_count = sum(1 for issue in issues.values() if issue["state"] == "open")
            self.assertLessEqual(open_count, 1)
            return json.loads(buf.getvalue())

        # Lifecycle 1: A opens 9001, B comments on 9001, C closes 9001.
        self.assertEqual(run_cli("47000000001", failed=True)["decision"]["action"], "open")
        self.assertEqual(run_cli("47000000002", failed=True)["decision"]["action"], "comment")
        self.assertEqual(run_cli("47000000003", failed=False)["decision"]["action"], "close")
        self.assertEqual(issues[9001]["state"], "closed")

        # Lifecycle 2: D opens 9002.
        self.assertEqual(run_cli("47000000004", failed=True)["decision"]["action"], "open")
        self.assertEqual(issues[9002]["state"], "open")

        # Rerun B (identical failure): must NOT post a second comment on 9002.
        rerun_b_same = run_cli("47000000002", failed=True)
        self.assertEqual(rerun_b_same["decision"]["action"], "noop")
        self.assertEqual(rerun_b_same["decision"]["issue_number"], 9001)
        self.assertEqual(len(comments[9002]), 0)

        # Rerun B (changed failing jobs): updates original comment on 9001 in place, 0 POSTs.
        run_jobs_map["47000000002"] = [{"name": "Verify changed services (governance-api)", "conclusion": "failure"}]
        rerun_b_changed = run_cli("47000000002", failed=True)
        self.assertEqual(rerun_b_changed["decision"]["action"], "update_comment")
        self.assertEqual(rerun_b_changed["decision"]["issue_number"], 9001)
        self.assertEqual(len(comment_patches), 1)
        self.assertEqual(len(comments[9002]), 0)

        # Rerun A (opened closed 9001): noop on identical jobs, PATCHes 9001 body on changed jobs, 0 comments on 9002.
        self.assertEqual(run_cli("47000000001", failed=True)["decision"]["action"], "noop")
        run_jobs_map["47000000001"] = [{"name": "Docker build dry run (research-base)", "conclusion": "failure"}]
        rerun_a_changed = run_cli("47000000001", failed=True)
        self.assertEqual(rerun_a_changed["decision"]["action"], "update_issue")
        self.assertEqual(rerun_a_changed["decision"]["issue_number"], 9001)
        self.assertEqual(issue_body_patches, [9001])
        self.assertEqual(issues[9001]["state"], "closed")
        self.assertEqual(len(comments[9002]), 0)

        # Passing reruns of historical C or B (recorded on closed 9001) must NOT comment on or close open 9002.
        rerun_c_pass = run_cli("47000000003", failed=False)
        self.assertEqual(rerun_c_pass["decision"]["action"], "noop")
        self.assertEqual(rerun_c_pass["decision"]["reason"], "scheduled_run_already_recorded_on_closed_issue")
        run_jobs_map["47000000002"] = [{"name": "Run baseline stage-0 gate", "conclusion": "success"}]
        rerun_b_pass = run_cli("47000000002", failed=False)
        self.assertEqual(rerun_b_pass["decision"]["action"], "noop")
        self.assertEqual(rerun_b_pass["decision"]["reason"], "scheduled_run_already_recorded_on_closed_issue")
        self.assertEqual(issues[9002]["state"], "open")
        self.assertEqual(len(comments[9002]), 0)

        # New run E comments on 9002; new run F closes 9002.
        self.assertEqual(run_cli("47000000005", failed=True)["decision"]["action"], "comment")
        self.assertEqual(len(comments[9002]), 1)
        self.assertEqual(run_cli("47000000006", failed=False)["decision"]["action"], "close")
        self.assertEqual(issues[9002]["state"], "closed")

        # Historical rerun B after all issues closed must NOT open a third issue.
        run_jobs_map["47000000002"] = [{"name": "Verify changed services (governance-api)", "conclusion": "failure"}]
        rerun_b_no_open = run_cli("47000000002", failed=True)
        self.assertEqual(rerun_b_no_open["decision"]["action"], "noop")
        self.assertEqual(len(issue_posts), 2)

        self.assertTrue(issue_list_states and all(state == "all" for state in issue_list_states))
        for rid, post_count in comment_posts_by_run.items():
            self.assertLessEqual(post_count, 1, f"run {rid} exceeded 1 comment POST")
        self.assertEqual(comment_posts_by_run.get("47000000001", 0), 0)
        self.assertEqual(comment_posts_by_run.get("47000000002", 0), 1)
        self.assertEqual(comment_posts_by_run.get("47000000003", 0), 1)
        self.assertEqual(comment_posts_by_run.get("47000000004", 0), 0)
        self.assertEqual(comment_posts_by_run.get("47000000005", 0), 1)
        self.assertEqual(comment_posts_by_run.get("47000000006", 0), 1)

    def test_decide_recovery_reuses_comment_on_duplicate_open_issue_and_closes_all(self) -> None:
        decision = ci_stage0.decide_nightly_issue_action(
            event_name="schedule",
            ref="refs/heads/dev",
            needs_results=self.REAL_PASSING_NEEDS,
            open_issues=[
                {"number": 9001, "state": "open", "body": "primary"},
                {"number": 9002, "state": "open", "body": "duplicate"},
            ],
            existing_comments=[
                {
                    "id": 888,
                    "issue_number": 9002,
                    "body": "prior failure\n<!-- pantheon-stage0-run-id:46999999999 -->\n",
                }
            ],
            run_url="https://github.com/ajoe734/pantheon/actions/runs/46999999999",
            head_sha=self.REAL_HEAD_SHA,
            run_id="46999999999",
        )
        self.assertEqual(decision["action"], "close")
        self.assertEqual(decision["comment_action"], "update_comment")
        self.assertEqual(decision["comment_id"], 888)
        self.assertEqual(decision["comment_issue_number"], 9002)
        self.assertEqual(decision["issue_numbers"], [9001, 9002])
        self.assertIn("#9001", decision["body"])


if __name__ == "__main__":
    unittest.main()
