#!/usr/bin/env python3
"""Fast pre-review checks and exact-head dispatch merge preparation.

Used by:
- ``.github/workflows/pr-fast-ci.yml`` (``check``): validates added/modified
  Python, YAML (including duplicate mapping keys), JSON, and shell files in
  the pull request diff so pre-review pushes finish in minutes.
- ``.github/workflows/branch-ci.yml`` (``prepare-dispatch-merge``): when
  dispatched for a pull request head after approval (or manually before
  review), fetches live ``origin/<base_ref>`` and constructs a detached
  two-parent merge commit ``[base_tip, expected_head_sha]`` so the full suite
  checks the exact merged result just like a ``pull_request`` event.
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
OID_RE = re.compile(r"^[0-9a-f]{40}$")
SAFE_REF_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
DEFAULT_DISPATCH_WORKFLOW_PATH = ".github/workflows/branch-ci.yml"
PERSONA_OWNER_CONTRACT_WORKFLOW_PATH = ".github/workflows/persona-owner-contract.yml"
# Exact 39-entry path filter migrated from .github/workflows/persona-owner-contract.yml
# pull_request.paths so post-approval Branch CI Gate calls the contract workflow on the
# exact same PR-changed paths against the pinned merged tree.
PERSONA_OWNER_CONTRACT_PATHS: tuple[str, ...] = (
    "services/persona/**",
    "services/capital/**",
    "services/deployment/**",
    "services/governance/**",
    "services/registry/**",
    "services/runtime-manager/**",
    "services/control-plane/governance/**",
    "services/service_token_file.py",
    "services/dev-paper-principal-issuer/**",
    "scripts/*dev_paper_principal*.py",
    "scripts/test_governance_runtime_image.py",
    "scripts/test_dev_deployment_tenant.py",
    "scripts/dev_release_artifacts.py",
    "scripts/test_dev_release_artifacts.py",
    "scripts/dev_release_artifact_driver.py",
    "scripts/test_dev_release_artifact_driver.py",
    "scripts/capture_dev_artifact_baseline.py",
    "scripts/test_capture_dev_artifact_baseline.py",
    "scripts/dev_candidate_receipt.py",
    "scripts/test_dev_candidate_receipt.py",
    "scripts/dev_remote_guarded_exec.py",
    "scripts/dev_remote_watchdog.py",
    "scripts/test_dev_remote_guarded_exec.py",
    "scripts/fetch_dev_artifact_evidence.py",
    "scripts/test_fetch_dev_artifact_evidence.py",
    "scripts/dev_artifact_compensation_evidence.py",
    "scripts/compensate_cross_repo_release.sh",
    "scripts/test_dev_artifact_compensation_evidence.py",
    "scripts/test_deploy_nonprod_artifact_restore.py",
    "scripts/test_nonprod_dev_artifact_workflow.py",
    "scripts/run_dev_paper_baseline_with_diagnostics.sh",
    "scripts/test_dev_paper_release_stimulus.py",
    "docker-compose.yml",
    "docker-compose.control.yml",
    "scripts/deploy_nonprod_vm.sh",
    ".github/workflows/nonprod-deploy.yml",
    "services/control-plane/bff/**",
    "tests/persona_capital_write_owner/**",
    ".github/workflows/persona-owner-contract.yml",
)
VALID_WORKFLOW_MODES = frozenset({"100644", "100755"})


class UniqueKeySafeLoader(yaml.SafeLoader):
    """Reject duplicate explicit mapping keys while supporting Compose merges."""

    def __init__(self, stream: Any) -> None:
        super().__init__(stream)
        self._active_merge_nodes: set[int] = set()

    def construct_mapping(
        self,
        node: yaml.nodes.MappingNode,
        deep: bool = False,
    ) -> dict[Any, Any]:
        if not isinstance(node, yaml.nodes.MappingNode):
            raise yaml.constructor.ConstructorError(
                None,
                None,
                f"expected a mapping node, but found {node.id}",
                node.start_mark,
            )
        merged: dict[Any, Any] = {}
        explicit: dict[Any, Any] = {}
        seen_merge_key = False
        for key_node, value_node in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                if seen_merge_key:
                    raise yaml.constructor.ConstructorError(
                        "while constructing a mapping",
                        node.start_mark,
                        "duplicate key '<<'",
                        key_node.start_mark,
                    )
                seen_merge_key = True
                if isinstance(value_node, yaml.nodes.MappingNode):
                    merge_nodes = [value_node]
                elif isinstance(value_node, yaml.nodes.SequenceNode):
                    merge_nodes = []
                    for subnode in value_node.value:
                        if not isinstance(subnode, yaml.nodes.MappingNode):
                            raise yaml.constructor.ConstructorError(
                                "while constructing a mapping",
                                node.start_mark,
                                f"expected a mapping for merging, but found {subnode.id}",
                                subnode.start_mark,
                            )
                        merge_nodes.append(subnode)
                else:
                    raise yaml.constructor.ConstructorError(
                        "while constructing a mapping",
                        node.start_mark,
                        f"expected a mapping or list of mappings for merging, but found {value_node.id}",
                        value_node.start_mark,
                    )
                for merge_node in merge_nodes:
                    node_id = id(merge_node)
                    if node_id in self._active_merge_nodes:
                        raise yaml.constructor.ConstructorError(
                            "while constructing a mapping",
                            node.start_mark,
                            "recursive merge mapping",
                            merge_node.start_mark,
                        )
                    self._active_merge_nodes.add(node_id)
                    try:
                        merge_map = self.construct_mapping(merge_node, deep=deep)
                    finally:
                        self._active_merge_nodes.discard(node_id)
                    for m_key, m_val in merge_map.items():
                        merged.setdefault(m_key, m_val)
                continue
            if key_node.tag == "tag:yaml.org,2002:value":
                key_node.tag = "tag:yaml.org,2002:str"
            key = self.construct_object(key_node, deep=deep)
            try:
                seen = key in explicit
            except TypeError as exc:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"unhashable key: {key!r}",
                    key_node.start_mark,
                ) from exc
            if seen:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"duplicate key {key!r}",
                    key_node.start_mark,
                )
            explicit[key] = self.construct_object(value_node, deep=deep)
        merged.update(explicit)
        return merged


def _construct_compose_tag(
    loader: UniqueKeySafeLoader,
    node: yaml.nodes.Node,
) -> Any:
    if isinstance(node, yaml.nodes.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    if isinstance(node, yaml.nodes.MappingNode):
        return loader.construct_mapping(node, deep=True)
    if isinstance(node, yaml.nodes.ScalarNode):
        return loader.construct_scalar(node)
    raise yaml.constructor.ConstructorError(
        "while constructing compose tag",
        node.start_mark,
        f"unsupported node {node.id}",
        node.start_mark,
    )


UniqueKeySafeLoader.add_constructor("!override", _construct_compose_tag)
UniqueKeySafeLoader.add_constructor("!reset", _construct_compose_tag)


def _git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"git {' '.join(args)} failed").strip()
        raise RuntimeError(f"git {' '.join(args)}: {detail}")
    return proc


def _commit_exists(root: Path, rev: str) -> bool:
    if not rev:
        return False
    return _git(root, "cat-file", "-e", f"{rev}^{{commit}}", check=False).returncode == 0


def _validate_safe_base_ref(base_ref: str) -> str:
    cleaned = str(base_ref or "").strip()
    if (
        not cleaned
        or cleaned.startswith(("/", "-"))
        or cleaned.endswith("/")
        or ".." in cleaned
        or not SAFE_REF_RE.fullmatch(cleaned)
    ):
        raise ValueError(f"unsafe base ref: {base_ref!r}")
    return cleaned


def _validate_safe_workflow_path(workflow_path: str) -> str:
    cleaned = str(workflow_path or "").strip()
    if (
        not cleaned
        or cleaned.startswith(("/", "-"))
        or cleaned.endswith("/")
        or ".." in cleaned
        or "\\" in cleaned
        or not cleaned.startswith(".github/workflows/")
        or not cleaned.endswith((".yml", ".yaml"))
        or not SAFE_REF_RE.fullmatch(cleaned)
    ):
        raise ValueError(f"unsafe workflow path: {workflow_path!r}")
    return cleaned


def _git_workflow_blob(root: Path, rev: str, workflow_path: str) -> tuple[str, str]:
    proc = _git(root, "ls-tree", rev, "--", workflow_path, check=False)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"git ls-tree {rev} failed").strip()
        raise RuntimeError(
            f"failed to inspect workflow {workflow_path!r} at {rev}: {detail}"
        )
    lines = [line for line in proc.stdout.splitlines() if line]
    if len(lines) != 1 or "\t" not in lines[0]:
        raise RuntimeError(
            f"workflow {workflow_path!r} is missing or ambiguous at {rev}"
        )
    meta, path = lines[0].split("\t", 1)
    parts = meta.split()
    if len(parts) != 3:
        raise RuntimeError(
            f"unexpected git ls-tree metadata for {workflow_path!r} at {rev}: {meta!r}"
        )
    mode, obj_type, oid = parts
    oid_lower = oid.lower()
    if (
        path != workflow_path
        or obj_type != "blob"
        or mode not in VALID_WORKFLOW_MODES
        or not OID_RE.fullmatch(oid_lower)
    ):
        raise RuntimeError(
            f"invalid workflow entry for {workflow_path!r} at {rev}: "
            f"{mode} {obj_type} {oid} {path}"
        )
    return mode, oid_lower


def _compile_github_path_pattern(pattern: str) -> re.Pattern[str]:
    """Compile a GitHub Actions ``paths:`` glob without letting ``*`` cross ``/``."""
    parts: list[str] = ["^"]
    idx = 0
    length = len(pattern)
    while idx < length:
        if pattern[idx : idx + 3] == "/**" and idx + 3 == length:
            parts.append("/.+")
            idx += 3
        elif pattern[idx : idx + 3] == "**/":
            parts.append("(?:.+/)?")
            idx += 3
        elif pattern[idx : idx + 2] == "**":
            parts.append(".*")
            idx += 2
        elif pattern[idx] == "*":
            parts.append("[^/]*")
            idx += 1
        elif pattern[idx] == "?":
            parts.append("[^/]")
            idx += 1
        else:
            parts.append(re.escape(pattern[idx]))
            idx += 1
    parts.append("$")
    return re.compile("".join(parts))


_COMPILED_PERSONA_OWNER_CONTRACT_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    _compile_github_path_pattern(pat) for pat in PERSONA_OWNER_CONTRACT_PATHS
)


def match_persona_owner_contract_paths(
    paths: Sequence[str],
    patterns: Sequence[str] = PERSONA_OWNER_CONTRACT_PATHS,
) -> list[str]:
    """Return sorted unique paths matching any GitHub Actions path pattern."""
    compiled = (
        _COMPILED_PERSONA_OWNER_CONTRACT_PATTERNS
        if tuple(patterns) == PERSONA_OWNER_CONTRACT_PATHS
        else tuple(_compile_github_path_pattern(pat) for pat in patterns)
    )
    matched: list[str] = []
    seen: set[str] = set()
    for raw_path in paths:
        norm = str(raw_path or "")
        while norm.startswith("./"):
            norm = norm[2:]
        if not norm or norm in seen:
            continue
        if any(regex.match(norm) for regex in compiled):
            seen.add(norm)
            matched.append(norm)
    return sorted(matched)


def _pr_diff_paths(root: Path, base_rev: str, head_rev: str) -> list[str]:
    """Return all added/modified/deleted/type-changed paths between base and head."""
    raw_diff = subprocess.run(
        ["git", "-C", str(root), "diff", "--name-status", "--no-renames", "-z", base_rev, head_rev],
        capture_output=True,
        check=False,
    )
    if raw_diff.returncode != 0:
        detail = (raw_diff.stderr or raw_diff.stdout).decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git diff --name-status --no-renames -z {base_rev} {head_rev}: {detail}")
    tokens = [tok.decode("utf-8", errors="surrogateescape") for tok in raw_diff.stdout.split(b"\x00")]
    if tokens and tokens[-1] == "":
        tokens.pop()
    paths: list[str] = []
    idx = 0
    while idx < len(tokens):
        status = tokens[idx]
        idx += 1
        if not status:
            continue
        if status.startswith(("R", "C")):
            if idx + 1 >= len(tokens):
                break
            paths.append(tokens[idx])
            paths.append(tokens[idx + 1])
            idx += 2
        else:
            if idx >= len(tokens):
                break
            paths.append(tokens[idx])
            idx += 1
    return sorted(dict.fromkeys(paths))


def resolve_changed_files(
    *,
    root: Path,
    base_sha: str = "",
    head_sha: str = "HEAD",
    pr_head_sha: str = "",
    base_ref: str = "dev",
) -> tuple[list[str], str]:
    """Return added/modified repository-relative paths and the diff spec used."""
    head = str(head_sha or "HEAD").strip()
    pr_head = str(pr_head_sha or "").strip()
    base = str(base_sha or "").strip()
    ref = str(base_ref or "dev").strip()

    parents_out = _git(root, "rev-list", "--parents", "-n", "1", head).stdout.split()
    parents = parents_out[1:]
    if len(parents) == 2 and pr_head and parents[1] == pr_head:
        diff_args = [parents[0], head]
        spec = f"{parents[0]}..{head}"
    elif ref and _commit_exists(root, f"origin/{ref}"):
        target = pr_head or head
        diff_args = [f"origin/{ref}...{target}"]
        spec = f"origin/{ref}...{target}"
    elif base and base != "0" * 40 and _commit_exists(root, base):
        target = pr_head or head
        diff_args = [base, target]
        spec = f"{base}..{target}"
    elif _commit_exists(root, f"{head}^"):
        diff_args = [f"{head}^", head]
        spec = f"{head}^..{head}"
    else:
        return [], "none"

    raw_diff = subprocess.run(
        ["git", "-C", str(root), "diff", "--name-status", "--no-renames", "-z", *diff_args],
        capture_output=True,
        check=False,
    )
    if raw_diff.returncode != 0:
        detail = (raw_diff.stderr or raw_diff.stdout).decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git diff --name-status --no-renames -z: {detail}")
    tokens = [tok.decode("utf-8", errors="surrogateescape") for tok in raw_diff.stdout.split(b"\x00")]
    if tokens and tokens[-1] == "":
        tokens.pop()
    changed: list[str] = []
    idx = 0
    while idx < len(tokens):
        status = tokens[idx]
        idx += 1
        if not status:
            continue
        if status.startswith(("R", "C")):
            if idx + 1 >= len(tokens):
                break
            rel_path = tokens[idx + 1]
            idx += 2
            changed.append(rel_path)
        else:
            if idx >= len(tokens):
                break
            rel_path = tokens[idx]
            idx += 1
            if status.startswith(("A", "M", "T")):
                changed.append(rel_path)
    return sorted(dict.fromkeys(changed)), spec


def _check_python(path: Path, rel_path: str) -> str | None:
    try:
        source = path.read_text(encoding="utf-8")
        ast.parse(source, filename=rel_path)
    except (OSError, UnicodeDecodeError, SyntaxError) as exc:
        return f"python syntax error in {rel_path}: {exc}"
    return None


def _check_yaml(path: Path, rel_path: str) -> str | None:
    try:
        source = path.read_text(encoding="utf-8")
        list(yaml.load_all(source, Loader=UniqueKeySafeLoader))  # noqa: S506
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        return f"yaml error in {rel_path}: {exc}"
    return None


def _check_json(path: Path, rel_path: str) -> str | None:
    try:
        source = path.read_text(encoding="utf-8")
        json.loads(source)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return f"json error in {rel_path}: {exc}"
    return None


def _check_shell(path: Path, rel_path: str) -> str | None:
    proc = subprocess.run(
        ["bash", "-n", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "bash -n failed").strip()
        return f"shell syntax error in {rel_path}: {detail}"
    return None


def run_fast_checks(
    *,
    root: Path = REPO_ROOT,
    base_sha: str = "",
    head_sha: str = "HEAD",
    pr_head_sha: str = "",
    base_ref: str = "dev",
) -> dict[str, Any]:
    """Run syntax and duplicate-key checks over added/modified files."""
    files, diff_spec = resolve_changed_files(
        root=root,
        base_sha=base_sha,
        head_sha=head_sha,
        pr_head_sha=pr_head_sha,
        base_ref=base_ref,
    )
    checked: list[str] = []
    errors: list[str] = []
    counts = {"python": 0, "yaml": 0, "json": 0, "shell": 0, "skipped": 0}

    for rel_path in files:
        target = root / rel_path
        if not target.is_file():
            counts["skipped"] += 1
            continue
        suffix = target.suffix.lower()
        error: str | None = None
        if suffix == ".py":
            counts["python"] += 1
            error = _check_python(target, rel_path)
        elif suffix in {".yml", ".yaml"}:
            counts["yaml"] += 1
            error = _check_yaml(target, rel_path)
        elif suffix == ".json":
            counts["json"] += 1
            error = _check_json(target, rel_path)
        elif suffix == ".sh":
            counts["shell"] += 1
            error = _check_shell(target, rel_path)
        else:
            counts["skipped"] += 1
            continue
        checked.append(rel_path)
        if error:
            errors.append(error)

    return {
        "ok": not errors,
        "diff_spec": diff_spec,
        "checked_files": checked,
        "counts": counts,
        "errors": errors,
    }


def _write_step_summary(path: str, report: dict[str, Any]) -> None:
    counts = report["counts"]
    lines = [
        "### PR fast checks",
        f"- Result: **{'PASS' if report['ok'] else 'FAIL'}**",
        f"- Diff: `{report['diff_spec']}`",
        (
            f"- Checked: {len(report['checked_files'])} file(s) "
            f"(py={counts['python']}, yaml={counts['yaml']}, "
            f"json={counts['json']}, sh={counts['shell']}, "
            f"other={counts['skipped']})"
        ),
    ]
    if report["errors"]:
        lines.append("")
        lines.append("Errors:")
        for err in report["errors"]:
            lines.append(f"- `{err}`")
    with open(path, "a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def _fetch_pull_request(repo: str, pr_number: int) -> Mapping[str, Any]:
    cleaned_repo = str(repo or "").strip()
    if not cleaned_repo or "/" not in cleaned_repo:
        raise ValueError(f"repository slug 'owner/repo' is required to validate PR #{pr_number}")
    proc = subprocess.run(
        ["gh", "api", f"repos/{cleaned_repo}/pulls/{pr_number}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"gh api pulls/{pr_number} failed").strip()
        raise RuntimeError(f"failed to load PR #{pr_number} from {cleaned_repo}: {detail}")
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"PR #{pr_number} response was not valid JSON: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise RuntimeError(f"PR #{pr_number} response must be a JSON object")
    return payload


def _validate_open_pr_binding(
    pr: Mapping[str, Any],
    *,
    pr_number: int,
    expected_head_sha: str,
    expected_base_ref: str,
    expected_head_ref: str,
) -> None:
    if not isinstance(pr, Mapping):
        raise RuntimeError(f"PR #{pr_number} payload must be a mapping")
    state = str(pr.get("state") or "").strip().lower()
    if state != "open":
        raise RuntimeError(f"PR #{pr_number} must be open, got {state or 'unknown'!r}")
    base = pr.get("base")
    head = pr.get("head")
    if not isinstance(base, Mapping) or not isinstance(head, Mapping):
        raise RuntimeError(f"PR #{pr_number} payload missing base/head metadata")
    pr_base_ref = str(base.get("ref") or "").strip()
    if pr_base_ref != expected_base_ref:
        raise RuntimeError(
            f"PR #{pr_number} base ref mismatch: expected {expected_base_ref!r}, got {pr_base_ref!r}"
        )
    pr_head_ref = str(head.get("ref") or "").strip()
    if pr_head_ref != expected_head_ref:
        raise RuntimeError(
            f"PR #{pr_number} head ref mismatch: expected {expected_head_ref!r}, got {pr_head_ref!r}"
        )
    pr_head_sha = str(head.get("sha") or "").strip().lower()
    if pr_head_sha != expected_head_sha:
        raise RuntimeError(
            f"PR #{pr_number} head SHA mismatch: expected {expected_head_sha}, got {pr_head_sha!r}"
        )


def _write_github_output(path: str, values: Mapping[str, str]) -> None:
    with open(path, "a", encoding="utf-8") as handle:
        for key, value in values.items():
            handle.write(f"{key}={value}\n")


def prepare_dispatch_merge(
    *,
    event: str,
    expected_head_sha: str,
    pr_number: str = "",
    base_ref: str = "dev",
    ref_name: str = "",
    github_sha: str = "",
    repo: str = "",
    pin_base: bool = False,
    pinned_base_sha: str = "",
    expected_merge_tree: str = "",
    require_pinned_base: bool = False,
    workflow_path: str = DEFAULT_DISPATCH_WORKFLOW_PATH,
    persona_contract_workflow_path: str = "",
    github_output: str = "",
    update_submodules: bool = False,
    root: Path = REPO_ROOT,
    pr_loader: Callable[[str, int], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Prepare a detached merge commit ``[base_tip, expected_head_sha]``."""
    event_name = str(event or "").strip()
    pr_num = str(pr_number or "").strip()
    if event_name == "workflow_call":
        if not pr_num:
            raise ValueError("pr_number is required for workflow_call merge preparation")
        if not str(expected_head_sha or "").strip():
            raise ValueError(
                "expected_head_sha is required for workflow_call merge preparation"
            )
    elif event_name != "workflow_dispatch" or not pr_num:
        return {"merged": False, "reason": "not a PR workflow_dispatch"}

    head_sha = str(expected_head_sha or "").strip().lower()
    if not OID_RE.fullmatch(head_sha):
        raise ValueError(f"expected_head_sha must be 40 lowercase hex, got {expected_head_sha!r}")
    if not pr_num.isdigit() or int(pr_num) <= 0:
        raise ValueError(f"pr_number must be a positive integer, got {pr_number!r}")
    pr_int = int(pr_num)
    safe_base = _validate_safe_base_ref(base_ref)
    if safe_base != "dev":
        raise ValueError(f"PR workflow_dispatch base_ref must be 'dev', got {base_ref!r}")
    cleaned_workflow_path = _validate_safe_workflow_path(workflow_path)
    cleaned_persona_wf = (
        _validate_safe_workflow_path(persona_contract_workflow_path)
        if str(persona_contract_workflow_path or "").strip()
        else ""
    )

    if github_sha:
        gh_sha = str(github_sha).strip().lower()
        if gh_sha != head_sha:
            raise RuntimeError(
                f"dispatch github.sha mismatch: expected {head_sha}, got {gh_sha}"
            )

    actual_head = _git(root, "rev-parse", "HEAD").stdout.strip().lower()
    if actual_head != head_sha:
        raise RuntimeError(
            f"checkout HEAD mismatch: expected {head_sha}, got {actual_head}"
        )

    expected_tree = str(expected_merge_tree or "").strip().lower()
    if expected_tree and not OID_RE.fullmatch(expected_tree):
        raise ValueError(
            f"expected_merge_tree must be 40 lowercase hex, got {expected_merge_tree!r}"
        )

    if pin_base:
        cleaned_ref_name = str(ref_name or "").strip()
        if (
            not cleaned_ref_name
            or cleaned_ref_name in {"dev", "master"}
            or cleaned_ref_name.startswith(("publish/", "promote/"))
        ):
            raise ValueError(
                f"PR workflow_dispatch ref_name must be a PR branch, got {ref_name!r}"
            )
        loader = pr_loader or _fetch_pull_request
        pr_payload = loader(repo, pr_int)
        _validate_open_pr_binding(
            pr_payload,
            pr_number=pr_int,
            expected_head_sha=head_sha,
            expected_base_ref=safe_base,
            expected_head_ref=cleaned_ref_name,
        )
        is_shallow = _git(root, "rev-parse", "--is-shallow-repository").stdout.strip().lower()
        if is_shallow == "true":
            _git(root, "fetch", "--no-tags", "--unshallow", "origin")
        _git(root, "fetch", "--no-tags", "origin", safe_base)
        base_tip = _git(root, "rev-parse", f"origin/{safe_base}").stdout.strip().lower()
        if not OID_RE.fullmatch(base_tip):
            raise RuntimeError(f"could not resolve origin/{safe_base} to a commit SHA")
    elif require_pinned_base or pinned_base_sha:
        pinned = str(pinned_base_sha or "").strip().lower()
        if not OID_RE.fullmatch(pinned):
            raise ValueError(
                f"pinned_base_sha must be 40 lowercase hex, got {pinned_base_sha!r}"
            )
        if require_pinned_base and not expected_tree:
            raise ValueError(
                "expected_merge_tree is required when require_pinned_base is set"
            )
        if not _commit_exists(root, pinned):
            is_shallow = _git(root, "rev-parse", "--is-shallow-repository").stdout.strip().lower()
            if is_shallow == "true":
                _git(root, "fetch", "--no-tags", "--unshallow", "origin")
            _git(root, "fetch", "--no-tags", "origin", safe_base, check=False)
            if not _commit_exists(root, pinned):
                _git(root, "fetch", "--no-tags", "origin", pinned, check=False)
        if not _commit_exists(root, pinned):
            raise RuntimeError(f"pinned base commit {pinned} is not available locally")
        base_tip = pinned
    else:
        is_shallow = _git(root, "rev-parse", "--is-shallow-repository").stdout.strip().lower()
        if is_shallow == "true":
            _git(root, "fetch", "--no-tags", "--unshallow", "origin")
        _git(root, "fetch", "--no-tags", "origin", safe_base)
        base_tip = _git(root, "rev-parse", f"origin/{safe_base}").stdout.strip().lower()
        if not OID_RE.fullmatch(base_tip):
            raise RuntimeError(f"could not resolve origin/{safe_base} to a commit SHA")

    _git(root, "checkout", "--detach", base_tip)
    merge_proc = _git(
        root,
        "-c",
        "user.name=Pantheon CI",
        "-c",
        "user.email=pantheon-ci@noreply.local",
        "merge",
        "--no-ff",
        "--no-edit",
        "-m",
        f"Merge {head_sha} into {base_tip}",
        head_sha,
        check=False,
    )
    if merge_proc.returncode != 0:
        _git(root, "merge", "--abort", check=False)
        detail = (merge_proc.stderr or merge_proc.stdout or "merge conflict").strip()
        raise RuntimeError(
            f"failed to merge PR #{pr_num} head {head_sha} into {safe_base} {base_tip}: {detail}"
        )

    parents_out = _git(root, "rev-list", "--parents", "-n", "1", "HEAD").stdout.split()
    merge_commit = parents_out[0].lower()
    parents = [p.lower() for p in parents_out[1:]]
    if parents != [base_tip, head_sha]:
        raise RuntimeError(
            f"prepared merge parents mismatch: expected [{base_tip}, {head_sha}], got {parents}"
        )

    merge_tree = _git(root, "rev-parse", "HEAD^{tree}").stdout.strip().lower()
    if expected_tree and merge_tree != expected_tree:
        raise RuntimeError(
            f"prepared merge tree mismatch: expected {expected_tree}, got {merge_tree}"
        )

    head_wf_mode, head_wf_oid = _git_workflow_blob(root, head_sha, cleaned_workflow_path)
    merged_wf_mode, merged_wf_oid = _git_workflow_blob(root, "HEAD", cleaned_workflow_path)
    if (head_wf_mode, head_wf_oid) != (merged_wf_mode, merged_wf_oid):
        raise RuntimeError(
            f"workflow drift for PR #{pr_num}: {cleaned_workflow_path} at head "
            f"{head_sha[:12]} ({head_wf_mode}:{head_wf_oid[:12]}) differs from merged "
            f"tree {merge_tree[:12]} against {safe_base} {base_tip[:12]} "
            f"({merged_wf_mode}:{merged_wf_oid[:12]}); GitHub Actions loaded the head "
            f"workflow definition and cannot run updated {safe_base} workflow "
            f"jobs/steps/timeouts. Refresh the PR branch from origin/{safe_base} "
            f"(merge or rebase), push a new head, and re-handoff for independent review."
        )

    persona_matched: bool | None = None
    persona_matched_paths: list[str] = []
    if cleaned_persona_wf:
        pr_changed = _pr_diff_paths(root, base_tip, "HEAD")
        persona_matched_paths = match_persona_owner_contract_paths(pr_changed)
        persona_matched = bool(persona_matched_paths)
        if persona_matched:
            p_head_mode, p_head_oid = _git_workflow_blob(root, head_sha, cleaned_persona_wf)
            p_merged_mode, p_merged_oid = _git_workflow_blob(root, "HEAD", cleaned_persona_wf)
            if (p_head_mode, p_head_oid) != (p_merged_mode, p_merged_oid):
                raise RuntimeError(
                    f"workflow drift for PR #{pr_num}: {cleaned_persona_wf} at head "
                    f"{head_sha[:12]} ({p_head_mode}:{p_head_oid[:12]}) differs from merged "
                    f"tree {merge_tree[:12]} against {safe_base} {base_tip[:12]} "
                    f"({p_merged_mode}:{p_merged_oid[:12]}); GitHub Actions loaded the head "
                    f"workflow definition and cannot run updated {safe_base} workflow "
                    f"jobs/steps/timeouts. Refresh the PR branch from origin/{safe_base} "
                    f"(merge or rebase), push a new head, and re-handoff for independent review."
                )

    if update_submodules and (root / ".gitmodules").is_file():
        _git(root, "submodule", "update", "--init", "--recursive")

    if github_output:
        output_fields = {"base_sha": base_tip, "merge_tree": merge_tree}
        if persona_matched is not None:
            output_fields["persona_owner_contract_matched"] = (
                "true" if persona_matched else "false"
            )
        _write_github_output(github_output, output_fields)

    result: dict[str, Any] = {
        "merged": True,
        "pr_number": pr_int,
        "base_ref": safe_base,
        "base_sha": base_tip,
        "base_tip": base_tip,
        "head_sha": head_sha,
        "merge_commit": merge_commit,
        "merge_tree": merge_tree,
        "workflow_path": cleaned_workflow_path,
        "workflow_blob": merged_wf_oid,
        "parents": parents,
    }
    if persona_matched is not None:
        result["persona_owner_contract_matched"] = persona_matched
        result["persona_owner_contract_matched_paths"] = persona_matched_paths
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command")

    check_p = subparsers.add_parser("check", help="Run fast syntax and duplicate-key checks")
    check_p.add_argument("--base-sha", default="")
    check_p.add_argument("--head-sha", default="HEAD")
    check_p.add_argument("--pr-head-sha", default="")
    check_p.add_argument("--base-ref", default="dev")
    check_p.add_argument("--repo-root", default=str(REPO_ROOT))
    check_p.add_argument("--github-step-summary", default="")

    merge_p = subparsers.add_parser(
        "prepare-dispatch-merge",
        help="Merge expected PR head into live base ref for PR workflow_dispatch runs",
    )
    merge_p.add_argument("--event", required=True)
    merge_p.add_argument("--expected-head-sha", default="")
    merge_p.add_argument("--pr-number", default="")
    merge_p.add_argument("--base-ref", default="dev")
    merge_p.add_argument("--ref-name", default="")
    merge_p.add_argument("--github-sha", default="")
    merge_p.add_argument("--repo", default="")
    merge_p.add_argument("--pin-base", action="store_true")
    merge_p.add_argument("--pinned-base-sha", default="")
    merge_p.add_argument("--expected-merge-tree", default="")
    merge_p.add_argument("--require-pinned-base", action="store_true")
    merge_p.add_argument("--workflow-path", default=DEFAULT_DISPATCH_WORKFLOW_PATH)
    merge_p.add_argument("--persona-contract-workflow-path", default="")
    merge_p.add_argument("--github-output", default="")
    merge_p.add_argument("--update-submodules", action="store_true")
    merge_p.add_argument("--repo-root", default=str(REPO_ROOT))

    return parser


def main(argv: list[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    if not args_list or args_list[0].startswith("-"):
        args_list = ["check", *args_list]
    args = build_parser().parse_args(args_list)

    if args.command == "prepare-dispatch-merge":
        try:
            result = prepare_dispatch_merge(
                event=args.event,
                expected_head_sha=args.expected_head_sha,
                pr_number=args.pr_number,
                base_ref=args.base_ref,
                ref_name=args.ref_name,
                github_sha=args.github_sha,
                repo=args.repo,
                pin_base=bool(args.pin_base),
                pinned_base_sha=args.pinned_base_sha,
                expected_merge_tree=args.expected_merge_tree,
                require_pinned_base=bool(args.require_pinned_base),
                workflow_path=args.workflow_path,
                persona_contract_workflow_path=args.persona_contract_workflow_path,
                github_output=args.github_output,
                update_submodules=bool(args.update_submodules),
                root=Path(args.repo_root),
            )
        except (RuntimeError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(result, sort_keys=True))
        return 0

    try:
        report = run_fast_checks(
            root=Path(args.repo_root),
            base_sha=args.base_sha,
            head_sha=args.head_sha,
            pr_head_sha=args.pr_head_sha,
            base_ref=args.base_ref,
        )
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    if args.github_step_summary:
        _write_step_summary(args.github_step_summary, report)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
