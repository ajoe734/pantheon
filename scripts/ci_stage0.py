#!/usr/bin/env python3
from __future__ import annotations

import argparse
import fnmatch
import importlib.util
import json
import os
import posixpath
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path, PurePosixPath
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MATRIX_PATH = ROOT / ".github" / "pantheon-stage0-matrix.json"
DEFAULT_DOC_PATH = ROOT / "Pantheon_GCP_GitHub_Docker_正式部署與環境設計_v2.md"
DEFAULT_COMPOSE_PATH = ROOT / "docker-compose.yml"
EXTRA_COMPOSE_PATHS = [ROOT / "docker-compose.control.yml"]  # builds feedback from an image docker-compose.yml does not
WAVE1_HEADING = "### 4.3 Wave 1 core service inventory"
NIGHTLY_STAGE0_ISSUE_LABEL = "ci:nightly-stage0"
NIGHTLY_STAGE0_ISSUE_LABEL_COLOR = "b60205"
NIGHTLY_STAGE0_ISSUE_LABEL_DESCRIPTION = "Nightly Stage 0 CI on dev failure visibility"
NIGHTLY_STAGE0_ISSUE_TITLE = "Nightly Stage 0 CI on dev is failing"
NIGHTLY_STAGE0_TARGET_REF = "refs/heads/dev"
NIGHTLY_STAGE0_REPORTER_JOB_NAME = "Report nightly stage-0 status"
NIGHTLY_STAGE0_FAILURE_CONCLUSIONS = frozenset(
    {"failure", "cancelled", "timed_out", "action_required", "startup_failure"}
)


class Stage0ConfigError(RuntimeError):
    pass


def normalize_path(path: str | Path) -> str:
    return PurePosixPath(str(path)).as_posix()


def load_json(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise Stage0ConfigError(f"Missing config file: {path}") from exc
    except json.JSONDecodeError as exc:
        raise Stage0ConfigError(f"Invalid JSON in {path}: {exc}") from exc


def parse_wave1_inventory_ids(doc_path: Path = DEFAULT_DOC_PATH) -> list[str]:
    text = doc_path.read_text(encoding="utf-8")
    try:
        start = text.index(WAVE1_HEADING)
    except ValueError as exc:
        raise Stage0ConfigError(f"Missing heading in deployment doc: {WAVE1_HEADING}") from exc

    ids: list[str] = []
    seen: set[str] = set()
    in_table = False
    for line in text[start:].splitlines()[1:]:
        if line.startswith("### ") and in_table:
            break
        if not line.startswith("|"):
            continue
        in_table = True
        if set(line.replace("|", "").strip()) == {"-"}:
            continue
        cells = line.split("|")
        if len(cells) < 3:
            continue
        first_cell = cells[1]
        for service_id in re.findall(r"`([^`]+)`", first_cell):
            if service_id not in seen:
                ids.append(service_id)
                seen.add(service_id)
    return ids


def compose_placeholders(compose_path: Path) -> dict[str, str]:
    """Placeholder values for variables the compose file requires (``${VAR:?msg}``) so ``config`` resolves without deploy secrets."""
    required = re.findall(r"\$\{(\w+):?\?", compose_path.read_text(encoding="utf-8")) if compose_path.is_file() else []
    return {name: "import-smoke-placeholder" for name in required if not os.environ.get(name)}


def parse_compose_services_details(compose_path: Path = DEFAULT_COMPOSE_PATH) -> dict[str, dict[str, Any]]:
    """Compose services built from project code; ``docker compose config`` resolves profiles and ${VAR:-default}."""
    result = subprocess.run(
        ["docker", "compose", "--file", str(compose_path), "--profile", "*", "config", "--format", "json"],
        capture_output=True,
        text=True,
        env={**os.environ, **compose_placeholders(compose_path)},
    )
    if result.returncode != 0:
        raise Stage0ConfigError(f"docker compose config failed for {compose_path}: {result.stderr.strip()}")
    details: dict[str, dict[str, Any]] = {}
    for name, service in json.loads(result.stdout)["services"].items():
        build = service.get("build")
        if not build or name == "openclaw-gateway":  # upstream node gateway, not project code
            continue
        context = os.path.relpath(build["context"], compose_path.parent)
        details[name] = {
            "context": context,
            "dockerfile": posixpath.normpath(posixpath.join(context, build.get("dockerfile", "Dockerfile"))),
            "args": [f"{key}={value}" for key, value in (build.get("args") or {}).items()],
            "environment": service.get("environment") or {},
            "entrypoint": service.get("entrypoint"),
            "command": service.get("command"),
        }
    return details


def dockerfile_instruction(dockerfile_text: str, name: str) -> list[str]:
    """Argv of the last ENTRYPOINT/CMD instruction; shell form is wrapped as ``sh -c``."""
    joined = re.sub(r"\\\n", " ", dockerfile_text)
    found = re.findall(rf"^{name}\s+(.*)$", joined, re.MULTILINE)
    if not found:
        return []
    raw = found[-1].strip()
    return json.loads(raw) if raw.startswith("[") else ["sh", "-c", raw]


def effective_argv(details: dict[str, Any], dockerfile_text: str) -> list[str]:
    """What the container runs: compose entrypoint/command layered over the Dockerfile ENTRYPOINT/CMD."""
    entrypoint = dockerfile_instruction(dockerfile_text, "ENTRYPOINT")
    command = dockerfile_instruction(dockerfile_text, "CMD")
    if details.get("entrypoint") is not None:
        entrypoint, command = details["entrypoint"], []  # compose clears the image CMD with an entrypoint
    if details.get("command") is not None:
        command = details["command"]
    return entrypoint + command


MODULE_CHECK = "import importlib, sys\nsys.path.insert(0, {path!r})\nmodule = importlib.import_module({module!r})\n"
APP_CHECK = "if not hasattr(module, {attr!r}):\n    raise SystemExit('{module}:{attr} is missing')\n"
# run_name is not __main__, so main guards stay quiet; runpy registers the module so dataclasses resolve.
SCRIPT_CHECK = (
    "import os, runpy, sys\nsys.path.insert(0, os.path.dirname(os.path.abspath({script!r})))\n"
    "runpy.run_path({script!r}, run_name='__import_check__')\n"
)


def resolve_import_check(argv: list[str]) -> list[str] | None:
    """Container command that imports the real entrypoint, or None when it has nothing to import (python -c)."""
    if argv[:1] and posixpath.basename(argv[0]) in ("sh", "bash") and argv[1:2] in (["-c"], ["-ec"]) and len(argv) > 2:
        argv = shlex.split(argv[2])
    while argv[:1] == ["exec"]:
        argv = argv[1:]
    program = posixpath.basename(argv[0]) if argv else ""
    if program in ("sh", "bash") and len(argv) > 1 and not argv[1].startswith("-"):
        return [program, "-n", argv[1]]
    if program.startswith("python") and len(argv) > 1:
        if argv[1] == "-c":
            return None
        if argv[1] == "-m" and argv[2] != "uvicorn":
            return ["python", "-c", MODULE_CHECK.format(path="", module=argv[2])]
        if argv[1] != "-m":
            return ["python", "-c", SCRIPT_CHECK.format(script=argv[1])]
        argv = argv[2:]
    if not argv or posixpath.basename(argv[0]) != "uvicorn":
        raise Stage0ConfigError(f"cannot derive an import check for entrypoint: {shlex.join(argv)}")
    spec = next(arg for arg in argv[1:] if ":" in arg and not arg.startswith("-"))
    app_dir = next((argv[i + 1] for i, arg in enumerate(argv) if arg == "--app-dir"), "")
    module, attr = spec.split(":", 1)
    return ["python", "-c", MODULE_CHECK.format(path=app_dir, module=module) + APP_CHECK.format(module=module, attr=attr)]


def compose_images(compose_path: Path = DEFAULT_COMPOSE_PATH) -> dict[str, dict[str, Any]]:
    """Group compose services by the image they build: {image_id: {dockerfile, context, args, services, compose}}."""
    images: dict[str, dict[str, Any]] = {}
    for path in [compose_path, *(EXTRA_COMPOSE_PATHS if compose_path == DEFAULT_COMPOSE_PATH else [])]:
        for name, details in parse_compose_services_details(path).items():
            image_id = re.sub(r"[^A-Za-z0-9._-]+", "-", details["dockerfile"])
            image = images.setdefault(image_id, {**details, "services": {}, "compose": path})
            if image["compose"] == path:
                image["services"][name] = details
    return images


DOCKERIGNORED_TOOLING_PREFIX = ".orchestrator/"


def image_affected(image: dict[str, Any], changed_files: list[str], root: Path = ROOT) -> bool:
    """True when the diff touches the Dockerfile, the compose file, .dockerignore, a file the Dockerfile or a command names, or context source."""
    dockerfile_text = (root / image["dockerfile"]).read_text(encoding="utf-8")
    run_text = " ".join(str((d.get("entrypoint"), d.get("command"))) for d in image.get("services", {}).values())
    compose = image.get("compose")
    compose_name = Path(compose).name if compose else "docker-compose.yml"
    context = posixpath.normpath(image["context"])
    for path in map(normalize_path, changed_files):
        relative = path if context == "." else path.removeprefix(context + "/")
        # Root-level .orchestrator/ is excluded from every root-context build by .dockerignore, so its sources never reach an image.
        dockerignored_tooling = path.startswith(DOCKERIGNORED_TOOLING_PREFIX)
        is_source = path.endswith(".py") and not PurePosixPath(path).name.startswith("test_") and not dockerignored_tooling
        in_context = context == "." or relative != path
        names_file = relative in dockerfile_text or relative in run_text or relative == ".dockerignore"
        if path in (image["dockerfile"], compose_name) or (in_context and (names_file or is_source)):
            return True
    return False


def run_import_smoke(image_id: str, image: dict[str, Any], tag_suffix: str, compose_path: Path = DEFAULT_COMPOSE_PATH) -> dict[str, str]:
    """Build one image and import-check every compose service that runs it; returns {service: result}."""
    dockerfile_text = (ROOT / image["dockerfile"]).read_text(encoding="utf-8")
    tag = f"pantheon-import-smoke/{image_id.lower()}:{tag_suffix}"
    build = ["docker", "build", "--file", image["dockerfile"]]
    for build_arg in image["args"]:
        build += ["--build-arg", build_arg]
    run_shell_command(shlex.join(build + ["--tag", tag, image["context"]]))

    # Some services open their Postgres stores while importing, so give them the compose postgres service.
    project = f"pantheon-import-smoke-{image_id.lower()}"
    needs_postgres = any("@postgres:" in str(v) for d in image["services"].values() for v in d["environment"].values())
    network = ["--network", f"{project}_default"] if needs_postgres else []
    compose_file = Path(image.get("compose", compose_path))
    compose_env = {**os.environ, **compose_placeholders(compose_file)}
    compose = ["docker", "compose", "--file", str(compose_file), "--project-name", project, "--profile", "core"]
    results = {}
    try:
        if needs_postgres:
            run_shell_command(shlex.join(compose + ["up", "--detach", "--wait", "postgres"]), env={**compose_env, "POSTGRES_PORT": "0"})  # no fixed host port
        for service, details in image["services"].items():
            check = resolve_import_check(effective_argv(details, dockerfile_text))
            if check is None:
                results[service] = "skipped: python -c entrypoint has nothing to import"
                continue
            env = [part for key, value in details["environment"].items() if value is not None for part in ("--env", f"{key}={value}")]
            try:
                run_shell_command(shlex.join(["docker", "run", "--rm", *network, *env, "--entrypoint", check[0], tag, *check[1:]]))
                results[service] = "passed"
            except subprocess.CalledProcessError as exc:
                results[service] = f"failed: exit {exc.returncode}"
    finally:
        if needs_postgres:
            subprocess.run(compose + ["down", "--volumes"], check=False, env=compose_env)
    return results


def ensure_sequence(name: str, value: Any) -> list[Any]:
    if not isinstance(value, list):
        raise Stage0ConfigError(f"{name} must be a JSON array")
    return value


def ensure_string(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise Stage0ConfigError(f"{name} must be a non-empty string")
    return value.strip()


def validate_paths_exist(label: str, paths: list[str], root: Path) -> None:
    for rel_path in paths:
        path = root / rel_path
        if not path.exists():
            raise Stage0ConfigError(f"{label} path does not exist: {rel_path}")


def validate_target(target: dict[str, Any], root: Path) -> None:
    target_id = ensure_string("target.id", target.get("id"))
    ensure_string(f"{target_id}.family", target.get("family"))
    ensure_string(f"{target_id}.profile", target.get("profile"))

    repo_paths = [ensure_string(f"{target_id}.repo_paths[]", item) for item in ensure_sequence(f"{target_id}.repo_paths", target.get("repo_paths", []))]
    changed_paths = [ensure_string(f"{target_id}.changed_paths[]", item) for item in ensure_sequence(f"{target_id}.changed_paths", target.get("changed_paths", []))]
    if not changed_paths:
        raise Stage0ConfigError(f"{target_id} must declare at least one changed_paths rule")
    validate_paths_exist(f"{target_id}.repo_paths", repo_paths, root)

    verify = target.get("verify")
    if verify is not None:
        if not isinstance(verify, dict):
            raise Stage0ConfigError(f"{target_id}.verify must be an object")
        for command in ensure_sequence(f"{target_id}.verify.commands", verify.get("commands", [])):
            ensure_string(f"{target_id}.verify.commands[]", command)
        for setup_command in ensure_sequence(f"{target_id}.verify.setup", verify.get("setup", [])):
            ensure_string(f"{target_id}.verify.setup[]", setup_command)
        if not verify.get("commands"):
            raise Stage0ConfigError(f"{target_id}.verify.commands must not be empty when verify exists")

    build = target.get("build")
    if build is not None:
        if not isinstance(build, dict):
            raise Stage0ConfigError(f"{target_id}.build must be an object")
        context = ensure_string(f"{target_id}.build.context", build.get("context"))
        dockerfile = ensure_string(f"{target_id}.build.dockerfile", build.get("dockerfile"))
        ensure_string(f"{target_id}.build.tag", build.get("tag"))
        for build_arg in ensure_sequence(f"{target_id}.build.args", build.get("args", [])):
            ensure_string(f"{target_id}.build.args[]", build_arg)
        validate_paths_exist(f"{target_id}.build", [context, dockerfile], root)


def load_config(matrix_path: Path = DEFAULT_MATRIX_PATH, doc_path: Path = DEFAULT_DOC_PATH) -> dict[str, Any]:
    config = load_json(matrix_path)

    schema_version = config.get("schema_version")
    if not isinstance(schema_version, int) or schema_version < 1:
        raise Stage0ConfigError("schema_version must be an integer >= 1")

    baseline = config.get("baseline")
    if not isinstance(baseline, dict):
        raise Stage0ConfigError("baseline must be an object")
    baseline_setup = ensure_sequence("baseline.setup", baseline.get("setup", []))
    baseline_commands = ensure_sequence("baseline.commands", baseline.get("commands", []))
    if not baseline_commands:
        raise Stage0ConfigError("baseline.commands must not be empty")
    for command in baseline_setup + baseline_commands:
        ensure_string("baseline command", command)

    global_paths = ensure_sequence("global_paths", config.get("global_paths", []))
    if not global_paths:
        raise Stage0ConfigError("global_paths must not be empty")
    for pattern in global_paths:
        ensure_string("global_paths[]", pattern)

    targets = ensure_sequence("targets", config.get("targets", []))
    if not targets:
        raise Stage0ConfigError("targets must not be empty")

    seen_ids: set[str] = set()
    for target in targets:
        if not isinstance(target, dict):
            raise Stage0ConfigError("Each target must be an object")
        target_id = ensure_string("target.id", target.get("id"))
        if target_id in seen_ids:
            raise Stage0ConfigError(f"Duplicate target id: {target_id}")
        seen_ids.add(target_id)
        validate_target(target, ROOT)

    documented_ids = parse_wave1_inventory_ids(doc_path)
    missing_ids = [service_id for service_id in documented_ids if service_id not in seen_ids]
    if missing_ids:
        raise Stage0ConfigError(
            "Wave 1 deployment doc service ids missing from stage-0 matrix: "
            + ", ".join(missing_ids)
        )

    doc_text = doc_path.read_text(encoding="utf-8")
    matrix_reference = normalize_path(matrix_path.relative_to(ROOT))
    if matrix_reference not in doc_text:
        raise Stage0ConfigError(
            f"Deployment doc must reference the machine-readable stage-0 matrix: {matrix_reference}"
        )

    return config


def matches_any(path: str, patterns: list[str]) -> bool:
    normalized = normalize_path(path)
    return any(fnmatch.fnmatchcase(normalized, pattern) for pattern in patterns)


def compute_changed_targets(config: dict[str, Any], changed_files: list[str]) -> dict[str, Any]:
    normalized_files = [normalize_path(path) for path in changed_files]
    global_changed = any(matches_any(path, config["global_paths"]) for path in normalized_files)
    targets = config["targets"]
    if global_changed:
        matched = list(targets)
    else:
        matched = [
            target
            for target in targets
            if any(matches_any(path, target["changed_paths"]) for path in normalized_files)
        ]

    target_ids = [target["id"] for target in matched]
    verify_ids = [target["id"] for target in matched if target.get("verify")]
    build_ids = [target["id"] for target in matched if target.get("build")]
    return {
        "global_changed": global_changed,
        "changed_files": normalized_files,
        "target_ids": target_ids,
        "verify_ids": verify_ids,
        "build_ids": build_ids,
    }


def diff_changed_files(base: str | None, head: str | None) -> tuple[list[str], bool]:
    if not base or not head or set(base) == {"0"}:
        return [], True

    ranges = (f"{base}...{head}", f"{base}..{head}")
    for revision_range in ranges:
        result = subprocess.run(
            ["git", "-C", str(ROOT), "diff", "--name-only", revision_range],
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            files = [line.strip() for line in result.stdout.splitlines() if line.strip()]
            return files, False
    raise Stage0ConfigError(
        f"Unable to diff changed files between {base!r} and {head!r}: {result.stderr.strip()}"
    )


def write_output(output_path: Path, key: str, value: str) -> None:
    delimiter = f"EOF_{secrets.token_hex(4)}"
    with output_path.open("a", encoding="utf-8") as handle:
        handle.write(f"{key}<<{delimiter}\n{value}\n{delimiter}\n")


def run_shell_command(command: str, env: dict[str, str] | None = None) -> None:
    stripped = command.strip()
    if stripped.startswith("python3 -m pip") and importlib.util.find_spec("pip") is None:
        raise Stage0ConfigError(
            "python3 -m pip is unavailable in this environment; provision pip or run the stage-0 baseline inside CI/container."
        )
    if stripped.startswith("docker build") and shutil.which("docker") is None:
        raise Stage0ConfigError(
            "docker is required for stage-0 build dry runs."
        )
    print(f"$ {command}", flush=True)
    subprocess.run(command, cwd=str(ROOT), shell=True, check=True, env=env)


def run_steps(steps: list[str]) -> None:
    for command in steps:
        run_shell_command(command)


def find_target(config: dict[str, Any], target_id: str) -> dict[str, Any]:
    for target in config["targets"]:
        if target["id"] == target_id:
            return target
    raise Stage0ConfigError(f"Unknown target id: {target_id}")


def cmd_validate(args: argparse.Namespace) -> int:
    config = load_config(args.matrix, args.doc)
    report = {
        "schema_version": config["schema_version"],
        "global_path_rules": len(config["global_paths"]),
        "target_count": len(config["targets"]),
        "documented_wave1_service_ids": parse_wave1_inventory_ids(args.doc),
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


def cmd_detect_changes(args: argparse.Namespace) -> int:
    config = load_config(args.matrix, args.doc)
    changed_files, fallback_full_sweep = diff_changed_files(args.base, args.head)
    report = compute_changed_targets(config, changed_files)
    if fallback_full_sweep:
        report["global_changed"] = True
        report["target_ids"] = [target["id"] for target in config["targets"]]
        report["verify_ids"] = [target["id"] for target in config["targets"] if target.get("verify")]
        report["build_ids"] = [target["id"] for target in config["targets"] if target.get("build")]

    print(json.dumps(report, indent=2, ensure_ascii=False))

    if args.github_output:
        write_output(args.github_output, "target_ids", json.dumps(report["target_ids"]))
        write_output(args.github_output, "verify_ids", json.dumps(report["verify_ids"]))
        write_output(args.github_output, "build_ids", json.dumps(report["build_ids"]))
        write_output(args.github_output, "changed_files", json.dumps(report["changed_files"]))
        write_output(args.github_output, "global_changed", str(report["global_changed"]).lower())
        write_output(args.github_output, "target_count", str(len(report["target_ids"])))
        write_output(args.github_output, "verify_count", str(len(report["verify_ids"])))
        write_output(args.github_output, "build_count", str(len(report["build_ids"])))
    return 0


def cmd_run_baseline(args: argparse.Namespace) -> int:
    config = load_config(args.matrix, args.doc)
    baseline = config["baseline"]
    run_steps(baseline.get("setup", []))
    run_steps(baseline["commands"])
    return 0


def cmd_run_target(args: argparse.Namespace) -> int:
    config = load_config(args.matrix, args.doc)
    target = find_target(config, args.target_id)

    if args.mode == "verify":
        verify = target.get("verify")
        if not verify:
            print(f"No verify steps declared for {args.target_id}.")
            return 0
        run_steps(verify.get("setup", []))
        run_steps(verify["commands"])
        return 0

    if args.mode == "build":
        build = target.get("build")
        if not build:
            print(f"No build steps declared for {args.target_id}.")
            return 0
        docker_tag = ensure_string("build.tag", build["tag"])
        if args.tag_suffix:
            docker_tag = f"{docker_tag}:{args.tag_suffix}"
        command_parts = ["docker", "build", "--file", build["dockerfile"]]
        for build_arg in ensure_sequence(f"{args.target_id}.build.args", build.get("args", [])):
            command_parts.extend(["--build-arg", ensure_string(f"{args.target_id}.build.args[]", build_arg)])
        command_parts.extend(["--tag", docker_tag, build["context"]])
        command = " ".join(shlex.quote(part) for part in command_parts)
        run_shell_command(command)
        return 0

    raise Stage0ConfigError(f"Unsupported mode: {args.mode}")


def cmd_import_smoke_plan(args: argparse.Namespace) -> int:
    """Emit the image ids to import-check: the ones the diff can affect, or every image when there is no base to diff."""
    changed_files, full_sweep = diff_changed_files(args.base, args.head)
    selected = [image_id for image_id, image in compose_images(args.compose).items() if full_sweep or image_affected(image, changed_files)]
    print(json.dumps(selected))
    if args.github_output:
        write_output(args.github_output, "image_ids", json.dumps(selected))
    return 0


def cmd_import_smoke_run(args: argparse.Namespace) -> int:
    images = compose_images(args.compose)
    if args.image_id not in images:
        raise Stage0ConfigError(f"Unknown image id: {args.image_id}")
    results = run_import_smoke(args.image_id, images[args.image_id], args.tag_suffix, args.compose)
    for service, result in results.items():
        print(f"import-smoke {args.image_id} {service}: {result}")
    return 1 if any(result.startswith("failed") for result in results.values()) else 0


def classify_nightly_run(
    needs_results: dict[str, Any],
    run_jobs: list[dict[str, Any]] | None = None,
    *,
    reporter_job_name: str = NIGHTLY_STAGE0_REPORTER_JOB_NAME,
) -> dict[str, Any]:
    """Classify a Stage 0 workflow run from `needs` and optional GitHub Actions run jobs."""
    failing_jobs: list[str] = []
    seen_names: set[str] = set()
    conclusions: set[str] = set()

    for job in run_jobs or []:
        if not isinstance(job, dict):
            continue
        name = str(job.get("name") or "").strip()
        if not name or name == reporter_job_name:
            continue
        conclusion = str(job.get("conclusion") or "").strip().lower()
        if conclusion in NIGHTLY_STAGE0_FAILURE_CONCLUSIONS:
            conclusions.add(conclusion)
            if name not in seen_names:
                seen_names.add(name)
                failing_jobs.append(name)

    needs_failing: list[str] = []
    for job_id, info in (needs_results or {}).items():
        result = info.get("result") if isinstance(info, dict) else info
        norm = str(result or "").strip().lower()
        if norm in NIGHTLY_STAGE0_FAILURE_CONCLUSIONS:
            conclusions.add(norm)
            needs_failing.append(str(job_id))

    if not failing_jobs and needs_failing:
        for job_id in needs_failing:
            if job_id not in seen_names:
                seen_names.add(job_id)
                failing_jobs.append(job_id)

    if not conclusions:
        overall = "success"
    elif conclusions == {"cancelled"}:
        overall = "cancelled"
    else:
        overall = "failure"

    return {
        "failed": bool(conclusions),
        "conclusion": overall,
        "failing_jobs": failing_jobs,
    }


def _extract_run_id(run_id: str = "", run_url: str = "") -> str:
    cleaned = str(run_id or "").strip()
    if cleaned:
        return cleaned
    match = re.search(r"/actions/runs/(\d+)(?:/|$)", str(run_url or ""))
    return match.group(1) if match else ""


def _nightly_run_marker(*, run_id: str = "", run_url: str = "") -> str:
    effective_run_id = _extract_run_id(run_id, run_url)
    if effective_run_id:
        return f"<!-- pantheon-stage0-run-id:{effective_run_id} -->"
    cleaned_url = str(run_url or "").strip()
    if cleaned_url:
        return f"<!-- pantheon-stage0-run-url:{cleaned_url} -->"
    return ""


def _body_matches_run(body: str, *, run_id: str = "", run_url: str = "") -> bool:
    text = str(body or "")
    if not text:
        return False
    marker = _nightly_run_marker(run_id=run_id, run_url=run_url)
    if marker and marker in text:
        return True
    cleaned_url = str(run_url or "").strip()
    if cleaned_url and "Scheduled Stage 0 CI on `dev`" in text:
        pattern = re.escape(cleaned_url) + r"(?![0-9A-Za-z_/-])"
        if re.search(pattern, text):
            return True
    return False


def _find_matching_run_comment(
    comments: list[dict[str, Any]] | None,
    *,
    run_id: str = "",
    run_url: str = "",
) -> dict[str, Any] | None:
    for comment in comments or []:
        if not isinstance(comment, dict):
            continue
        if comment.get("id") is None:
            continue
        if _body_matches_run(str(comment.get("body") or ""), run_id=run_id, run_url=run_url):
            return comment
    return None


def _extract_comment_issue_number(
    comment: dict[str, Any],
    *,
    fallback: int | None = None,
) -> int | None:
    raw_number = comment.get("issue_number")
    if raw_number is not None:
        try:
            return int(raw_number)
        except (TypeError, ValueError):
            pass
    for key in ("issue_url", "html_url"):
        url = str(comment.get(key) or "")
        match = re.search(r"/issues/(\d+)(?:$|[#/?])", url)
        if match:
            return int(match.group(1))
    return fallback


def _find_matching_run_issue(
    issues: list[dict[str, Any]] | None,
    *,
    run_id: str = "",
    run_url: str = "",
) -> dict[str, Any] | None:
    for issue in issues or []:
        if not isinstance(issue, dict):
            continue
        if issue.get("number") is None:
            continue
        if _body_matches_run(str(issue.get("body") or ""), run_id=run_id, run_url=run_url):
            return issue
    return None


def _split_nightly_issues(
    open_issues: list[dict[str, Any]] | None,
    closed_issues: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    by_number: dict[int, dict[str, Any]] = {}
    for source in (closed_issues or [], open_issues or []):
        for issue in source:
            if not isinstance(issue, dict) or "pull_request" in issue:
                continue
            if issue.get("number") is None:
                continue
            number = int(issue["number"])
            existing = by_number.get(number)
            if existing is None or str(issue.get("state") or "open").lower() == "open":
                by_number[number] = issue
    opened = sorted(
        (
            issue
            for issue in by_number.values()
            if str(issue.get("state") or "open").lower() == "open"
        ),
        key=lambda item: int(item["number"]),
    )
    closed = sorted(
        (
            issue
            for issue in by_number.values()
            if str(issue.get("state") or "").lower() == "closed"
        ),
        key=lambda item: int(item["number"]),
        reverse=True,
    )
    return opened, closed


def _normalize_open_nightly_issues(open_issues: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    opened, _ = _split_nightly_issues(open_issues)
    return opened


def _format_nightly_failure_body(
    *,
    conclusion: str,
    run_url: str,
    head_sha: str,
    failing_jobs: list[str],
    run_id: str = "",
) -> str:
    lines = [
        f"Scheduled Stage 0 CI on `dev` concluded `{conclusion}`.",
        "",
        f"- Run: {run_url}",
    ]
    if head_sha:
        lines.append(f"- Head SHA: `{head_sha}`")
    lines.append("")
    lines.append("Failing or cancelled jobs:")
    if failing_jobs:
        for name in failing_jobs:
            lines.append(f"- `{name}`")
    else:
        lines.append("- `(no individual failing job name returned)`")
    marker = _nightly_run_marker(run_id=run_id, run_url=run_url)
    if marker:
        lines.extend(["", marker])
    return "\n".join(lines) + "\n"


def _format_nightly_recovery_body(
    *,
    run_url: str,
    head_sha: str,
    run_id: str = "",
    duplicate_issue_numbers: list[int] | None = None,
) -> str:
    lines = [
        "Scheduled Stage 0 CI on `dev` passed every job; closing this issue.",
        "",
        f"- Passing run: {run_url}",
    ]
    if head_sha:
        lines.append(f"- Head SHA: `{head_sha}`")
    if duplicate_issue_numbers:
        refs = ", ".join(f"#{num}" for num in duplicate_issue_numbers)
        lines.append(f"- Also closed duplicate open issues: {refs}")
    marker = _nightly_run_marker(run_id=run_id, run_url=run_url)
    if marker:
        lines.extend(["", marker])
    return "\n".join(lines) + "\n"


def decide_nightly_issue_action(
    *,
    event_name: str,
    ref: str,
    needs_results: dict[str, Any],
    open_issues: list[dict[str, Any]],
    run_url: str,
    head_sha: str = "",
    run_id: str = "",
    run_jobs: list[dict[str, Any]] | None = None,
    existing_comments: list[dict[str, Any]] | None = None,
    closed_issues: list[dict[str, Any]] | None = None,
    label: str = NIGHTLY_STAGE0_ISSUE_LABEL,
    title: str = NIGHTLY_STAGE0_ISSUE_TITLE,
    reporter_job_name: str = NIGHTLY_STAGE0_REPORTER_JOB_NAME,
) -> dict[str, Any]:
    """Pure decision logic for the single `ci:nightly-stage0` visibility issue.

    Runtime budget: at most one open issue and at most one comment per scheduled run
    (across retries/reruns, duplicate open issues, and closed/new issue lifecycles);
    non-scheduled events and non-dev refs always return `noop`.
    """
    if event_name != "schedule" or ref != NIGHTLY_STAGE0_TARGET_REF:
        return {
            "action": "noop",
            "reason": "non_scheduled_or_non_dev",
            "issue_number": None,
            "issue_numbers": [],
            "comment_id": None,
            "failing_jobs": [],
            "conclusion": "ignored",
        }

    classified = classify_nightly_run(
        needs_results,
        run_jobs=run_jobs,
        reporter_job_name=reporter_job_name,
    )
    normalized_open, normalized_closed = _split_nightly_issues(open_issues, closed_issues)
    open_issue_numbers = {int(item["number"]) for item in normalized_open}
    primary_open_number = int(normalized_open[0]["number"]) if normalized_open else None

    matching_comment = _find_matching_run_comment(
        existing_comments,
        run_id=run_id,
        run_url=run_url,
    )
    matching_issue = _find_matching_run_issue(
        normalized_open + normalized_closed,
        run_id=run_id,
        run_url=run_url,
    )

    if classified["failed"]:
        body = _format_nightly_failure_body(
            conclusion=classified["conclusion"],
            run_url=run_url,
            head_sha=head_sha,
            failing_jobs=classified["failing_jobs"],
            run_id=run_id,
        )
        if matching_comment is not None:
            comment_id = int(matching_comment["id"])
            comment_issue_number = _extract_comment_issue_number(
                matching_comment,
                fallback=primary_open_number,
            )
            issue_numbers = [comment_issue_number] if comment_issue_number is not None else []
            if str(matching_comment.get("body") or "").strip() == body.strip():
                return {
                    "action": "noop",
                    "reason": "scheduled_run_already_reported_comment",
                    "issue_number": comment_issue_number,
                    "issue_numbers": issue_numbers,
                    "comment_id": comment_id,
                    "body": body,
                    "failing_jobs": classified["failing_jobs"],
                    "conclusion": classified["conclusion"],
                }
            return {
                "action": "update_comment",
                "reason": "scheduled_run_retry_update_comment",
                "issue_number": comment_issue_number,
                "issue_numbers": issue_numbers,
                "comment_id": comment_id,
                "body": body,
                "failing_jobs": classified["failing_jobs"],
                "conclusion": classified["conclusion"],
            }
        if matching_issue is not None:
            matched_number = int(matching_issue["number"])
            if str(matching_issue.get("body") or "").strip() == body.strip():
                return {
                    "action": "noop",
                    "reason": "scheduled_run_already_opened_issue",
                    "issue_number": matched_number,
                    "issue_numbers": [matched_number],
                    "comment_id": None,
                    "body": body,
                    "failing_jobs": classified["failing_jobs"],
                    "conclusion": classified["conclusion"],
                }
            return {
                "action": "update_issue",
                "reason": "scheduled_run_retry_update_issue",
                "issue_number": matched_number,
                "issue_numbers": [matched_number],
                "comment_id": None,
                "body": body,
                "failing_jobs": classified["failing_jobs"],
                "conclusion": classified["conclusion"],
            }
        if not normalized_open:
            return {
                "action": "open",
                "reason": "scheduled_run_failed_no_open_issue",
                "issue_number": None,
                "issue_numbers": [],
                "comment_id": None,
                "title": title,
                "labels": [label],
                "body": body,
                "failing_jobs": classified["failing_jobs"],
                "conclusion": classified["conclusion"],
            }
        issue_number = int(normalized_open[0]["number"])
        return {
            "action": "comment",
            "reason": "scheduled_run_failed_open_issue_exists",
            "issue_number": issue_number,
            "issue_numbers": [issue_number],
            "comment_id": None,
            "body": body,
            "failing_jobs": classified["failing_jobs"],
            "conclusion": classified["conclusion"],
        }

    if normalized_open:
        issue_numbers = [int(item["number"]) for item in normalized_open]
        primary_number = issue_numbers[0]
        if matching_comment is not None:
            comment_id = int(matching_comment["id"])
            comment_issue_number = _extract_comment_issue_number(
                matching_comment,
                fallback=primary_number,
            )
            if comment_issue_number is not None and comment_issue_number not in open_issue_numbers:
                return {
                    "action": "noop",
                    "reason": "scheduled_run_already_recorded_on_closed_issue",
                    "issue_number": comment_issue_number,
                    "issue_numbers": [comment_issue_number],
                    "comment_id": comment_id,
                    "failing_jobs": [],
                    "conclusion": "success",
                }
            target_comment_issue = comment_issue_number if comment_issue_number is not None else primary_number
            duplicate_numbers = [num for num in issue_numbers if num != target_comment_issue]
            body = _format_nightly_recovery_body(
                run_url=run_url,
                head_sha=head_sha,
                run_id=run_id,
                duplicate_issue_numbers=duplicate_numbers,
            )
            comment_action = (
                "noop"
                if str(matching_comment.get("body") or "").strip() == body.strip()
                else "update_comment"
            )
            return {
                "action": "close",
                "reason": "scheduled_run_passed_open_issue_exists",
                "issue_number": primary_number,
                "issue_numbers": issue_numbers,
                "comment_issue_number": target_comment_issue,
                "comment_action": comment_action,
                "comment_id": comment_id,
                "body": body,
                "failing_jobs": [],
                "conclusion": "success",
            }
        if matching_issue is not None and int(matching_issue["number"]) not in open_issue_numbers:
            matched_number = int(matching_issue["number"])
            return {
                "action": "noop",
                "reason": "scheduled_run_already_recorded_on_closed_issue",
                "issue_number": matched_number,
                "issue_numbers": [matched_number],
                "comment_id": None,
                "failing_jobs": [],
                "conclusion": "success",
            }
        duplicate_numbers = issue_numbers[1:]
        body = _format_nightly_recovery_body(
            run_url=run_url,
            head_sha=head_sha,
            run_id=run_id,
            duplicate_issue_numbers=duplicate_numbers,
        )
        return {
            "action": "close",
            "reason": "scheduled_run_passed_open_issue_exists",
            "issue_number": primary_number,
            "issue_numbers": issue_numbers,
            "comment_issue_number": primary_number,
            "comment_action": "create_comment",
            "comment_id": None,
            "body": body,
            "failing_jobs": [],
            "conclusion": "success",
        }

    return {
        "action": "noop",
        "reason": "scheduled_run_passed_no_open_issue",
        "issue_number": None,
        "issue_numbers": [],
        "comment_id": None,
        "failing_jobs": [],
        "conclusion": "success",
    }


def _github_api_request(
    method: str,
    url: str,
    token: str,
    payload: dict[str, Any] | None = None,
) -> Any:
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "pantheon-stage0-ci",
    }
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=30) as response:
        raw = response.read().decode("utf-8")
        return json.loads(raw) if raw.strip() else {}


def fetch_run_jobs(api_url: str, repository: str, run_id: str, token: str) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    page = 1
    while True:
        url = f"{api_url.rstrip('/')}/repos/{repository}/actions/runs/{run_id}/jobs?per_page=100&page={page}"
        data = _github_api_request("GET", url, token)
        batch = data.get("jobs") if isinstance(data, dict) else []
        if not isinstance(batch, list) or not batch:
            break
        jobs.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return jobs


def fetch_nightly_issues(
    api_url: str,
    repository: str,
    label: str,
    token: str,
    *,
    state: str = "all",
) -> list[dict[str, Any]]:
    encoded_label = urllib.parse.quote(label, safe="")
    encoded_state = urllib.parse.quote(state, safe="")
    issues: list[dict[str, Any]] = []
    page = 1
    while True:
        url = (
            f"{api_url.rstrip('/')}/repos/{repository}/issues"
            f"?state={encoded_state}&labels={encoded_label}&per_page=100&page={page}"
        )
        batch = _github_api_request("GET", url, token)
        if not isinstance(batch, list) or not batch:
            break
        issues.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return issues


def fetch_open_nightly_issues(
    api_url: str,
    repository: str,
    label: str,
    token: str,
) -> list[dict[str, Any]]:
    return fetch_nightly_issues(api_url, repository, label, token, state="open")


def fetch_issue_comments(
    api_url: str,
    repository: str,
    issue_number: int,
    token: str,
) -> list[dict[str, Any]]:
    comments: list[dict[str, Any]] = []
    page = 1
    while True:
        url = f"{api_url.rstrip('/')}/repos/{repository}/issues/{issue_number}/comments?per_page=100&page={page}"
        batch = _github_api_request("GET", url, token)
        if not isinstance(batch, list) or not batch:
            break
        comments.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return comments


def ensure_nightly_issue_label(
    api_url: str,
    repository: str,
    label: str,
    token: str,
) -> dict[str, Any]:
    base = f"{api_url.rstrip('/')}/repos/{repository}"
    encoded_label = urllib.parse.quote(label, safe="")
    try:
        _github_api_request("GET", f"{base}/labels/{encoded_label}", token)
        return {"label": label, "created": False}
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
    try:
        _github_api_request(
            "POST",
            f"{base}/labels",
            token,
            {
                "name": label,
                "color": NIGHTLY_STAGE0_ISSUE_LABEL_COLOR,
                "description": NIGHTLY_STAGE0_ISSUE_LABEL_DESCRIPTION,
            },
        )
        return {"label": label, "created": True}
    except urllib.error.HTTPError as exc:
        if exc.code == 422:
            return {"label": label, "created": False}
        raise


def execute_nightly_issue_action(
    decision: dict[str, Any],
    *,
    api_url: str,
    repository: str,
    token: str,
) -> dict[str, Any]:
    action = decision["action"]
    base = f"{api_url.rstrip('/')}/repos/{repository}"
    if action == "noop":
        return {"executed": False, "action": "noop"}
    if action == "open":
        for label in decision["labels"]:
            ensure_nightly_issue_label(api_url, repository, label, token)
        created = _github_api_request(
            "POST",
            f"{base}/issues",
            token,
            {
                "title": decision["title"],
                "body": decision["body"],
                "labels": decision["labels"],
            },
        )
        return {
            "executed": True,
            "action": "open",
            "issue_number": created.get("number"),
            "issue_url": created.get("html_url"),
        }
    if action == "update_issue":
        number = decision["issue_number"]
        updated = _github_api_request(
            "PATCH",
            f"{base}/issues/{number}",
            token,
            {"body": decision["body"]},
        )
        return {
            "executed": True,
            "action": "update_issue",
            "issue_number": number,
            "issue_url": updated.get("html_url"),
        }
    if action == "comment":
        number = decision["issue_number"]
        comment = _github_api_request(
            "POST",
            f"{base}/issues/{number}/comments",
            token,
            {"body": decision["body"]},
        )
        return {
            "executed": True,
            "action": "comment",
            "issue_number": number,
            "comment_id": comment.get("id"),
            "comment_url": comment.get("html_url"),
        }
    if action == "update_comment":
        number = decision["issue_number"]
        comment_id = decision["comment_id"]
        comment = _github_api_request(
            "PATCH",
            f"{base}/issues/comments/{comment_id}",
            token,
            {"body": decision["body"]},
        )
        return {
            "executed": True,
            "action": "update_comment",
            "issue_number": number,
            "comment_id": comment_id,
            "comment_url": comment.get("html_url"),
        }
    if action == "close":
        comment_issue_number = decision.get("comment_issue_number")
        if comment_issue_number is None and decision["issue_numbers"]:
            comment_issue_number = decision["issue_numbers"][0]
        comment_action = decision.get("comment_action", "create_comment")
        comment_id = decision.get("comment_id")
        comment_url = None
        if comment_issue_number is not None:
            if comment_action == "create_comment":
                comment = _github_api_request(
                    "POST",
                    f"{base}/issues/{comment_issue_number}/comments",
                    token,
                    {"body": decision["body"]},
                )
                comment_id = comment.get("id")
                comment_url = comment.get("html_url")
            elif comment_action == "update_comment" and comment_id is not None:
                comment = _github_api_request(
                    "PATCH",
                    f"{base}/issues/comments/{comment_id}",
                    token,
                    {"body": decision["body"]},
                )
                comment_url = comment.get("html_url")
        closed_numbers: list[int] = []
        for number in decision["issue_numbers"]:
            _github_api_request(
                "PATCH",
                f"{base}/issues/{number}",
                token,
                {"state": "closed", "state_reason": "completed"},
            )
            closed_numbers.append(number)
        return {
            "executed": True,
            "action": "close",
            "issue_numbers": closed_numbers,
            "comment_action": comment_action,
            "comment_issue_number": comment_issue_number,
            "comment_id": comment_id,
            "comment_url": comment_url,
        }
    raise Stage0ConfigError(f"Unsupported nightly issue action: {action}")


def cmd_report_nightly_status(args: argparse.Namespace) -> int:
    event_name = args.event_name or ""
    ref = args.ref or ""
    run_id = str(args.run_id or "").strip()
    run_url = args.run_url or ""
    if not run_url and args.server_url and args.repository and run_id:
        run_url = f"{args.server_url.rstrip('/')}/{args.repository}/actions/runs/{run_id}"

    try:
        needs_results = json.loads(args.needs_json) if args.needs_json else {}
    except json.JSONDecodeError as exc:
        raise Stage0ConfigError(f"Invalid --needs-json payload: {exc}") from exc
    if not isinstance(needs_results, dict):
        raise Stage0ConfigError("--needs-json must decode to a JSON object")

    if event_name != "schedule" or ref != NIGHTLY_STAGE0_TARGET_REF:
        decision = decide_nightly_issue_action(
            event_name=event_name,
            ref=ref,
            needs_results=needs_results,
            open_issues=[],
            run_url=run_url,
            head_sha=args.head_sha or "",
            run_id=run_id,
            label=args.label,
        )
        print(json.dumps({"decision": decision, "result": {"executed": False, "action": "noop"}}, indent=2))
        return 0

    token = args.token or os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    if not args.dry_run and (not token or not args.repository):
        raise Stage0ConfigError("report-nightly-status requires --repository and GH_TOKEN/GITHUB_TOKEN")

    run_jobs: list[dict[str, Any]] = []
    open_issues: list[dict[str, Any]] = []
    closed_issues: list[dict[str, Any]] = []
    existing_comments: list[dict[str, Any]] = []
    if token and args.repository:
        if run_id:
            try:
                run_jobs = fetch_run_jobs(args.api_url, args.repository, run_id, token)
            except (urllib.error.URLError, OSError) as exc:
                print(f"warning: failed to fetch run jobs from Actions API: {exc}", file=sys.stderr)
        classified = classify_nightly_run(needs_results, run_jobs=run_jobs)
        all_issues = fetch_nightly_issues(args.api_url, args.repository, args.label, token, state="all")
        open_issues, closed_issues = _split_nightly_issues(all_issues)
        if classified["failed"] or open_issues:
            for issue in open_issues + closed_issues:
                comment_count = issue.get("comments")
                if isinstance(comment_count, int) and not isinstance(comment_count, bool) and comment_count == 0:
                    continue
                issue_number = int(issue["number"])
                issue_comments = fetch_issue_comments(
                    args.api_url,
                    args.repository,
                    issue_number,
                    token,
                )
                annotated = [
                    {**comment, "issue_number": issue_number}
                    for comment in issue_comments
                    if isinstance(comment, dict)
                ]
                existing_comments.extend(annotated)
                if _find_matching_run_comment(annotated, run_id=run_id, run_url=run_url) is not None:
                    break

    decision = decide_nightly_issue_action(
        event_name=event_name,
        ref=ref,
        needs_results=needs_results,
        open_issues=open_issues,
        closed_issues=closed_issues,
        run_url=run_url,
        head_sha=args.head_sha or "",
        run_id=run_id,
        run_jobs=run_jobs,
        existing_comments=existing_comments,
        label=args.label,
    )
    if args.dry_run:
        result = {"executed": False, "action": decision["action"], "dry_run": True}
    else:
        result = execute_nightly_issue_action(
            decision,
            api_url=args.api_url,
            repository=args.repository,
            token=token,
        )
    print(json.dumps({"decision": decision, "result": result}, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Pantheon stage-0 CI helper")
    parser.add_argument(
      "--matrix",
      type=Path,
      default=DEFAULT_MATRIX_PATH,
      help="Path to the stage-0 matrix JSON file.",
    )
    parser.add_argument(
      "--doc",
      type=Path,
      default=DEFAULT_DOC_PATH,
      help="Path to the deployment design document.",
    )

    parser.add_argument("--compose", type=Path, default=DEFAULT_COMPOSE_PATH, help="Path to docker-compose.yml file.")

    subparsers = parser.add_subparsers(dest="command", required=True)

    validate = subparsers.add_parser("validate", help="Validate the stage-0 matrix and doc sync.")
    validate.set_defaults(func=cmd_validate)

    detect = subparsers.add_parser("detect-changes", help="Compute changed target ids from a git diff.")
    detect.add_argument("--base", default=os.environ.get("STAGE0_BASE_SHA"))
    detect.add_argument("--head", default=os.environ.get("STAGE0_HEAD_SHA"))
    detect.add_argument("--github-output", type=Path, default=None)
    detect.set_defaults(func=cmd_detect_changes)

    baseline = subparsers.add_parser("run-baseline", help="Run the baseline stage-0 checks.")
    baseline.set_defaults(func=cmd_run_baseline)

    run_target = subparsers.add_parser("run-target", help="Run verify/build steps for a single target id.")
    run_target.add_argument("--target-id", required=True)
    run_target.add_argument("--mode", choices=("verify", "build"), required=True)
    run_target.add_argument("--tag-suffix", default=os.environ.get("GITHUB_SHA", "local"))
    run_target.set_defaults(func=cmd_run_target)

    plan = subparsers.add_parser("import-smoke-plan", help="List compose images whose in-image import check must run.")
    plan.add_argument("--base", default=os.environ.get("STAGE0_BASE_SHA"))
    plan.add_argument("--head", default=os.environ.get("STAGE0_HEAD_SHA"))
    plan.add_argument("--github-output", type=Path, default=None)
    plan.set_defaults(func=cmd_import_smoke_plan)

    smoke = subparsers.add_parser("import-smoke", help="Build one compose image and import-check its services' entrypoints.")
    smoke.add_argument("--image-id", required=True)
    smoke.add_argument("--tag-suffix", default=os.environ.get("GITHUB_SHA", "local"))
    smoke.set_defaults(func=cmd_import_smoke_run)

    nightly = subparsers.add_parser(
        "report-nightly-status",
        help="Open, comment on, or close the single ci:nightly-stage0 issue for scheduled dev runs.",
    )
    nightly.add_argument("--event-name", default=os.environ.get("GITHUB_EVENT_NAME", ""))
    nightly.add_argument("--ref", default=os.environ.get("GITHUB_REF", ""))
    nightly.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY", ""))
    nightly.add_argument("--run-id", default=os.environ.get("GITHUB_RUN_ID", ""))
    nightly.add_argument("--head-sha", default=os.environ.get("GITHUB_SHA", ""))
    nightly.add_argument("--server-url", default=os.environ.get("GITHUB_SERVER_URL", "https://github.com"))
    nightly.add_argument("--api-url", default=os.environ.get("GITHUB_API_URL", "https://api.github.com"))
    nightly.add_argument("--run-url", default="")
    nightly.add_argument("--needs-json", default=os.environ.get("STAGE0_NEEDS_JSON", "{}"))
    nightly.add_argument("--label", default=NIGHTLY_STAGE0_ISSUE_LABEL)
    nightly.add_argument("--token", default="")
    nightly.add_argument("--dry-run", action="store_true")
    nightly.set_defaults(func=cmd_report_nightly_status)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return args.func(args)
    except Stage0ConfigError as exc:
        print(f"stage0-config-error: {exc}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as exc:
        return exc.returncode or 1


if __name__ == "__main__":
    raise SystemExit(main())
