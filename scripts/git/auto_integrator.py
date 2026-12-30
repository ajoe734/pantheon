#!/usr/bin/env python3
"""Conservative serialized integrator for canonical task PRs.

The auto-integrator closes the gap between a task becoming integration-eligible
and its PR actually landing in `dev`. Eligibility means either an exact
`review_approved` task or an active task whose canonical contract explicitly
permits merge-then-review. It is intentionally narrow:

* one process at a time via `.orchestrator/auto-integrator.lock`;
* only `review_approved` tasks with `task/<TASK-ID>` PRs into `dev`;
* no conflict resolution;
* no branch-protection bypass;
* unblock tasks instead of stranded PRs when the safe path fails.

Merge authority is delegated to `task_review_merge_gate`.  For a task whose
canonical contract requires independent review the integrator merges only the
exact head the assigned reviewer approved, never enables GitHub auto-merge,
never force-pushes a rebase over the reviewed head, and actively revokes an
auto-merge request it finds on an unapproved gated PR.  Tasks whose canonical
contract permits merge-then-review are held to the same exact-head checks,
smoke validation, and synchronous merge authority.

The default mode is dry-run. Pass `--execute` to mutate git/GitHub/task state.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import json
import math
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import hashlib
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator, Literal, Mapping, Sequence
from urllib.parse import quote


sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / ".orchestrator"))

import canonical_review_gate_ci  # noqa: E402  (local helper module)
import task_review_merge_gate as review_gate  # noqa: E402  (local helper module)
import github_review_bridge  # noqa: E402  (local helper module)
import multi_repo_registry  # noqa: E402  (orchestrator module)
import common as orchestrator_common  # noqa: E402  (canonical lock helpers)
import auto_integrator_unblock_contract as unblock_contract  # noqa: E402
from rewrite import integration_receipt  # noqa: E402  (DTG-INT-01 canonical receipt authority)


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = ROOT / ".orchestrator" / "config.json"
DEFAULT_STATUS = ROOT / "ai-status.json"
DEFAULT_DEV_BRANCH = "dev"
DEFAULT_TASK_PREFIX = "task/"
DISPOSABLE_MERGE_IDENTITY = (
    "-c",
    "user.name=Pantheon Auto Integrator",
    "-c",
    "user.email=pantheon-auto-integrator@noreply.local",
)
DEFAULT_LOCK = ".orchestrator/auto-integrator.lock"
DEFAULT_MERGE_METHOD = "merge"
UNBLOCK_REQUEST_SCHEMA = unblock_contract.REQUEST_SCHEMA
UNBLOCK_REQUEST_INBOX = unblock_contract.REQUEST_INBOX
DEFAULT_DEPLOY_ROOT = Path.home() / "pantheon-ci-deploy"
DEPLOY_ROOT = Path(
    os.environ.get("PANTHEON_DEPLOY_ROOT") or DEFAULT_DEPLOY_ROOT
).expanduser()
DEFAULT_LIVE_CONFIG = DEPLOY_ROOT / "runtime" / "live-supervisor-mainroot-config.json"
LIVE_CONFIG_ENV = "PANTHEON_LIVE_SUPERVISOR_CONFIG"
FINAL_MERGE_TIMEOUT_SECONDS = 60.0
LOCK_SCHEMA = "pantheon-auto-integrator-lock/v2"
SUCCESS_VALUES = {"SUCCESS", "SUCCESSFUL", "PASSED", "PASS", "SKIPPED", "NEUTRAL"}
PENDING_VALUES = {
    "PENDING",
    "QUEUED",
    "IN_PROGRESS",
    "REQUESTED",
    "WAITING",
    "EXPECTED",
}
FAILURE_VALUES = {
    "FAILURE",
    "FAILED",
    "ERROR",
    "CANCELLED",
    "CANCELED",
    "TIMED_OUT",
    "TIMEOUT",
    "ACTION_REQUIRED",
    "STARTUP_FAILURE",
}
IGNORABLE_DIAGNOSTIC_WORKFLOWS = frozenset({"Canonical Review Attestation Audit"})
CANONICAL_REVIEW_PUBLISHER_CHECK = "Publish canonical review status"
CANONICAL_REVIEW_PUBLISHER_WORKFLOWS = frozenset(
    {"Canonical Review Gate", "Pantheon canonical review gate"}
)
BRANCH_CI_DOCS_CLASSIFIER_CHECK = "Classify docs-only change"
BRANCH_CI_DOCS_CLASSIFIER_WORKFLOWS = frozenset({"Branch CI Gate"})
ALLOWED_PRE_REBASE_MERGE_STATES = {"CLEAN", "HAS_HOOKS", "BEHIND", "UNSTABLE", "UNKNOWN"}
ALLOWED_DIRECT_MERGE_STATES = {"CLEAN", "HAS_HOOKS", "UNSTABLE", "UNKNOWN"}
BEHIND_MERGE_STATE = "BEHIND"
PR_DETAIL_FIELDS = (
    "number,title,url,headRefName,headRefOid,baseRefName,isDraft,mergeStateStatus,"
    "reviewDecision,statusCheckRollup,state,mergeCommit,mergedAt,commits,"
    "autoMergeRequest"
)
_PR_DETAIL_REQUIRED_KEYS = frozenset(
    {
        "number",
        "url",
        "headRefOid",
        "headRefName",
        "baseRefName",
        "isDraft",
        "mergeStateStatus",
        "statusCheckRollup",
        "state",
        "autoMergeRequest",
    }
)


def missing_pr_safety_fields(pr: Mapping[str, Any]) -> tuple[str, ...]:
    """Return sorted safety-critical PR fields missing from ``pr``."""
    return tuple(sorted(_PR_DETAIL_REQUIRED_KEYS - set(pr.keys())))


_CHECK_RUN_ID_RE = re.compile(r"/actions/runs/(\d+)(?:/|$)")
PR_CACHE_SCHEMA = "pantheon-auto-integrator-pr-cache/v1"
DEFAULT_PR_CACHE_FILE = ".orchestrator/worker-runtime/auto-integrator-pr-cache.json"
PR_CACHE_MAX_ENTRIES = 64
PR_CACHE_MAX_WORKFLOW_IDS = 32
PR_CACHE_MAX_BYTES = 131072
PR_CACHE_WAITING_TTL_SECONDS = 30 * 60
PR_CACHE_ENTRY_RETENTION_SECONDS = 6 * 3600
PR_CACHE_WORKFLOW_ID_TTL_SECONDS = 6 * 3600
WORKFLOW_KEY_CANONICAL_REVIEW_GATE = "canonical_review_gate"
WORKFLOW_KEY_BRANCH_CI = "branch-ci.yml"


@dataclass(frozen=True)
class Settings:
    dev_branch: str = DEFAULT_DEV_BRANCH
    task_branch_prefix: str = DEFAULT_TASK_PREFIX
    lock_path: Path = ROOT / DEFAULT_LOCK
    max_tasks_per_run: int = 2
    smoke_commands: tuple[str, ...] = ()
    unblock_owner: str | None = None
    unblock_reviewer: str | None = None
    status_identity_sha256: str | None = None
    command_runtime_sha: str | None = None


@dataclass(frozen=True)
class TaskCandidate:
    task_id: str
    title: str
    owner: str
    reviewer: str
    branch: str
    repository_id: str = "pantheon"
    repository_slug: str = "ajoe734/pantheon"
    repository_root: Path = ROOT
    target_branch: str = DEFAULT_DEV_BRANCH
    dedicated_integration_path: bool = False
    scope_error: str | None = None
    raw_task: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CheckSummary:
    state: str
    total: int = 0
    failing: tuple[str, ...] = ()
    pending: tuple[str, ...] = ()
    ignored_diagnostic: tuple[str, ...] = ()


@dataclass
class IntegrationResult:
    task_id: str
    action: str
    detail: str
    pr_number: int | None = None
    pr_url: str = ""
    unblock_task_id: str | None = None
    dry_run: bool = True
    commands: list[list[str]] = field(default_factory=list)
    # Set only for a clean-trial-merge BEHIND PR awaiting per-repo routing;
    # (approved_at_text, head_sha). Never serialized.
    behind_route: tuple[str, str] | None = field(default=None, repr=False)

    def as_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "action": self.action,
            "detail": self.detail,
            "pr_number": self.pr_number,
            "pr_url": self.pr_url,
            "unblock_task_id": self.unblock_task_id,
            "dry_run": self.dry_run,
            "commands": self.commands,
        }


@dataclass(frozen=True)
class ReviewGate:
    """Canonical review-before-merge authority for one integration pass.

    Production runs read the bound status root. Tests inject the canonical
    task rows and audit events directly so the fail-closed rules can be proven
    without GitHub or a status root on disk.
    """

    status_root: Path = ROOT
    state: Mapping[str, Any] | None = None
    events: Sequence[Mapping[str, Any]] | None = None

    def decide(
        self,
        candidate: "TaskCandidate",
        pr: Mapping[str, Any] | None,
        settings: "Settings",
    ) -> review_gate.GateDecision:
        return review_gate.gate_for_task(
            candidate.task_id,
            pr,
            status_root=self.status_root,
            dev_branch=candidate.target_branch,
            task_branch_prefix=settings.task_branch_prefix,
            state=self.state,
            events=self.events,
        )


class AutoIntegratorError(RuntimeError):
    """Base auto-integrator failure."""


class IntegrationLockError(AutoIntegratorError):
    """The canonical integration lock cannot be used safely."""


class IntegrationLockHeld(IntegrationLockError):
    """Another live canonical integration runner owns the lock."""


class FinalMergeRevalidationError(AutoIntegratorError):
    """Live canonical state or PR state changed after smoke validation."""

    def __init__(
        self,
        reason: str,
        detail: str,
        *,
        waiting: bool = False,
        merge_state: str = "",
    ) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail
        self.waiting = waiting
        self.merge_state = merge_state


class ExecuteAuthorityError(AutoIntegratorError):
    """The live runner is not bound to its promoted runtime/config identity."""


class AmbiguousPullRequests(AutoIntegratorError):
    """More than one open PR claims the same exact task branch."""

    def __init__(self, branch: str, numbers: Sequence[Any]) -> None:
        rendered = ", ".join(f"#{number}" for number in numbers)
        super().__init__(f"multiple open PRs claim {branch}: {rendered}")
        self.branch = branch
        self.numbers = list(numbers)


class CommandFailure(AutoIntegratorError):
    def __init__(
        self,
        args: Sequence[str] | str,
        returncode: int,
        output: str = "",
        *,
        stdout: str = "",
        stderr: str = "",
    ) -> None:
        rendered = args if isinstance(args, str) else " ".join(args)
        combined_output = output
        if not combined_output:
            combined_output = f"{stderr}\n{stdout}".strip() if (stderr or stdout) else ""
        super().__init__(f"command failed ({returncode}): {rendered}\n{combined_output.strip()}")
        self.args_rendered = rendered
        self.returncode = returncode
        self.output = combined_output
        self.stdout = stdout
        self.stderr = stderr


class CommandRunner:
    def __init__(self) -> None:
        self.commands: list[list[str]] = []
        self.default_timeout: float | None = None

    def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path = ROOT,
        check: bool = True,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        command = [str(arg) for arg in args]
        self.commands.append(command)
        try:
            result = subprocess.run(
                command,
                cwd=str(cwd),
                env=dict(env) if env is not None else None,
                capture_output=True,
                text=True,
                timeout=timeout if timeout is not None else self.default_timeout,
            )
        except subprocess.TimeoutExpired:
            raise
        except OSError as exc:
            if check:
                raise CommandFailure(command, 127, str(exc)) from exc
            return subprocess.CompletedProcess(command, 127, "", str(exc))
        if check and result.returncode != 0:
            raise CommandFailure(command, result.returncode, result.stderr or result.stdout)
        return result

    def run_shell(
        self,
        command: str,
        *,
        cwd: Path,
        check: bool = True,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        self.commands.append(["sh", "-lc", command])
        try:
            result = subprocess.run(
                command,
                cwd=str(cwd),
                shell=True,
                env=dict(env) if env is not None else None,
                capture_output=True,
                text=True,
                timeout=timeout if timeout is not None else self.default_timeout,
            )
        except subprocess.TimeoutExpired:
            raise
        except OSError as exc:
            if check:
                raise CommandFailure(["sh", "-lc", command], 127, str(exc)) from exc
            return subprocess.CompletedProcess(["sh", "-lc", command], 127, "", str(exc))
        if check and result.returncode != 0:
            raise CommandFailure(command, result.returncode, result.stderr or result.stdout)
        return result


@contextmanager
def bounded_runner_timeout(
    runner: CommandRunner, timeout_seconds: float
) -> Iterator[None]:
    previous = runner.default_timeout
    runner.default_timeout = timeout_seconds
    try:
        yield
    finally:
        runner.default_timeout = previous


class GitHubJsonCommandRunner:
    """Adapt the integrator's recorded command runner to the bridge protocol."""

    def __init__(self, command_runner: CommandRunner, *, root: Path) -> None:
        self.command_runner = command_runner
        self.root = root

    def run_json(
        self,
        args: Sequence[str],
        *,
        payload: Mapping[str, Any] | None = None,
    ) -> Any:
        try:
            command = [str(arg) for arg in args]
            if payload is None:
                result = self.command_runner.run(command, cwd=self.root)
            else:
                try:
                    input_index = command.index("--input")
                    if command[input_index + 1] != "-":
                        raise ValueError("expected gh api --input - for JSON payload")
                except (ValueError, IndexError) as exc:
                    raise github_review_bridge.GitHubReviewBridgeError(
                        "GitHub bridge write command must use gh api --input -"
                    ) from exc
                # CommandRunner intentionally records only argv.  Materialize
                # the tiny request body in a private temporary file so its
                # normal subprocess path can give gh the same JSON body that
                # GhJsonRunner would write to stdin.
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    suffix=".json",
                ) as input_file:
                    json.dump(payload, input_file, ensure_ascii=False)
                    input_file.flush()
                    command[input_index + 1] = input_file.name
                    result = self.command_runner.run(command, cwd=self.root)
            text = (result.stdout or "").strip()
            return json.loads(text) if text else None
        except (CommandFailure, json.JSONDecodeError) as exc:
            raise github_review_bridge.GitHubReviewBridgeError(str(exc)) from exc


def _rollup_fingerprint(rollup: Any) -> str:
    """Stable digest of a PR statusCheckRollup for cache keying."""
    try:
        encoded = json.dumps(rollup, sort_keys=True, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError):
        encoded = repr(rollup).encode("utf-8", errors="replace")
    return hashlib.sha256(encoded).hexdigest()


def _safe_cache_timestamp(value: Any) -> float | None:
    """Return a validated finite non-negative float epoch timestamp or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    ts = float(value)
    if not math.isfinite(ts) or ts < 0.0:
        return None
    return ts


def _extract_http_response_parts(stdout: str) -> tuple[int | None, str, str]:
    """Split ``gh api -i`` output into ``(status_code, etag, body_text)``."""
    status_code: int | None = None
    etag = ""
    raw = stdout or ""
    lines = raw.splitlines(keepends=True)
    body_start = len(raw)
    offset = 0
    for line in lines:
        stripped = line.rstrip("\r\n")
        offset += len(line)
        if status_code is None:
            match = re.match(r"^HTTP/\S+\s+(\d{3})\b", stripped.strip())
            if match:
                status_code = int(match.group(1))
            continue
        if not stripped.strip():
            body_start = offset
            break
        if ":" in stripped:
            header_name, header_value = stripped.split(":", 1)
            if header_name.strip().lower() == "etag":
                etag = header_value.strip()
    body_text = raw[body_start:] if status_code is not None else ""
    return status_code, etag, body_text


def _extract_http_status_and_etag(stdout: str) -> tuple[int | None, str]:
    """Parse HTTP status code and ETag header from ``gh api -i`` output."""
    status_code, etag, _body = _extract_http_response_parts(stdout)
    return status_code, etag


def _probe_rest_endpoint_with_body(
    runner: CommandRunner,
    endpoint: str,
    *,
    root: Path = ROOT,
    etag: str | None = None,
    parse_json_body: bool = False,
) -> tuple[str, str, Any]:
    """Issue a conditional or seeding REST GET via ``gh api -i``.

    Returns ``(state, etag, body)`` where ``state`` is ``"not_modified"`` on
    HTTP 304, ``"modified"`` on HTTP 200 with a non-empty ETag (and valid JSON
    body when ``parse_json_body=True``), or ``"error"`` otherwise.
    """
    command = ["gh", "api", "-i"]
    if etag:
        command.extend(["-H", f"If-None-Match: {etag}"])
    command.append(endpoint)
    try:
        proc = runner.run(command, cwd=root, check=False)
    except subprocess.TimeoutExpired:
        raise
    except (CommandFailure, AutoIntegratorError, OSError):
        return "error", "", None
    status_code, new_etag, body_text = _extract_http_response_parts(proc.stdout or "")
    if status_code == 304 and etag:
        return "not_modified", etag, None
    if proc.returncode == 0 and status_code == 200 and new_etag:
        parsed_body: Any = None
        if parse_json_body:
            try:
                parsed_body = json.loads(body_text)
            except json.JSONDecodeError:
                return "error", "", None
        return "modified", new_etag, parsed_body
    return "error", "", None


def _probe_rest_endpoint_etag(
    runner: CommandRunner,
    endpoint: str,
    *,
    root: Path = ROOT,
    etag: str | None = None,
) -> tuple[str, str]:
    """Issue a conditional or seeding REST GET via ``gh api -i``."""
    state, new_etag, _body = _probe_rest_endpoint_with_body(
        runner, endpoint, root=root, etag=etag, parse_json_body=False
    )
    return state, new_etag


def _pr_conditional_endpoints(
    repository_slug: str,
    head_branch: str,
    target_branch: str,
    head_sha: str,
) -> list[tuple[str, str]]:
    """Return the 3 conditional REST endpoints ordered for fastest mismatch exit.

    Check-runs change most frequently on waiting PRs, so probing them first
    short-circuits on 1 REST call when CI advances.
    """
    slug = normalize_github_repo_slug(repository_slug)
    if "/" not in slug:
        return []
    owner, _repo = slug.split("/", 1)
    if not owner or not head_branch or not target_branch or not head_sha:
        return []
    head_param = quote(f"{owner}:{head_branch}", safe=":")
    base_param = quote(target_branch, safe="")
    return [
        (
            "check_runs_etag",
            f"repos/{slug}/commits/{head_sha}/check-runs?per_page=100",
        ),
        (
            "commit_status_etag",
            f"repos/{slug}/commits/{head_sha}/status?per_page=100",
        ),
        (
            "pulls_list_etag",
            f"repos/{slug}/pulls?head={head_param}&base={base_param}&state=open&per_page=10",
        ),
    ]


def _rest_bodies_match_pr(
    candidate: "TaskCandidate",
    pr: Mapping[str, Any],
    pulls_body: Any,
    check_runs_body: Any,
    status_body: Any,
) -> bool:
    """Verify all 3 REST response bodies match the GraphQL ``pr`` snapshot.

    Prevents caching a stale GraphQL PR snapshot bound to newer REST ETags
    when PR or CI state changes between the GraphQL fetch and ETag seeding.
    """
    del candidate
    # 1. Verify pulls list matches exact open PR identity & safety flags.
    if not isinstance(pulls_body, list) or len(pulls_body) != 1:
        return False
    item = pulls_body[0]
    if not isinstance(item, Mapping):
        return False
    if pr_number(item) != pr_number(pr):
        return False
    if normalize_state(item.get("state")) != "OPEN":
        return False
    head_obj = item.get("head") if isinstance(item.get("head"), Mapping) else {}
    base_obj = item.get("base") if isinstance(item.get("base"), Mapping) else {}
    expected_sha = str(pr.get("headRefOid") or "").strip().lower()
    if not expected_sha or str(head_obj.get("sha") or "").strip().lower() != expected_sha:
        return False
    if str(head_obj.get("ref") or "") != str(pr.get("headRefName") or ""):
        return False
    if str(base_obj.get("ref") or "") != str(pr.get("baseRefName") or ""):
        return False
    if not isinstance(item.get("draft"), bool) or item["draft"] != bool(pr.get("isDraft")):
        return False
    if (item.get("auto_merge") is not None) != has_auto_merge_request(pr):
        return False

    # 2. Verify check-runs match GraphQL CheckRun rollup exactly (no truncation).
    if not isinstance(check_runs_body, Mapping):
        return False
    raw_runs = check_runs_body.get("check_runs")
    total_count = check_runs_body.get("total_count")
    if (
        not isinstance(raw_runs, list)
        or isinstance(total_count, bool)
        or not isinstance(total_count, int)
        or total_count > len(raw_runs)
    ):
        return False
    rest_check_counts: Counter[tuple[str, str, str]] = Counter()
    for run in raw_runs:
        if not isinstance(run, Mapping):
            return False
        rest_check_counts[
            (
                str(run.get("name") or "").strip(),
                normalize_state(run.get("status")),
                normalize_state(run.get("conclusion")),
            )
        ] += 1

    rollup = pr.get("statusCheckRollup")
    if not isinstance(rollup, list):
        return False
    gql_check_counts: Counter[tuple[str, str, str]] = Counter()
    status_rollup_items: list[Mapping[str, Any]] = []
    for entry in rollup:
        if not isinstance(entry, Mapping):
            return False
        typename = str(entry.get("__typename") or "").strip()
        if typename == "StatusContext" or ("context" in entry and typename != "CheckRun"):
            status_rollup_items.append(entry)
        elif typename == "CheckRun" or ("context" not in entry and "name" in entry):
            gql_check_counts[
                (
                    str(entry.get("name") or "").strip(),
                    normalize_state(entry.get("status")),
                    normalize_state(entry.get("conclusion")),
                )
            ] += 1
        else:
            return False
    if rest_check_counts != gql_check_counts:
        return False

    # 3. Verify combined commit status matches latest StatusContext states.
    if not isinstance(status_body, Mapping):
        return False
    raw_statuses = status_body.get("statuses")
    if not isinstance(raw_statuses, list):
        return False
    rest_statuses: dict[str, str] = {}
    for st in raw_statuses:
        if not isinstance(st, Mapping):
            return False
        ctx = str(st.get("context") or "").strip()
        if not ctx:
            return False
        if ctx not in rest_statuses:
            rest_statuses[ctx] = normalize_state(st.get("state"))
    gql_statuses: dict[str, str] = {}
    for st in latest_check_runs(status_rollup_items):
        if not isinstance(st, Mapping):
            return False
        ctx = str(st.get("context") or st.get("name") or "").strip()
        if not ctx:
            return False
        gql_statuses[ctx] = normalize_state(st.get("state") or st.get("conclusion"))
    if rest_statuses != gql_statuses:
        return False

    return True


def _probe_cached_pr_unchanged(
    candidate: "TaskCandidate",
    entry: Mapping[str, Any],
    runner: CommandRunner,
    *,
    root: Path = ROOT,
) -> bool:
    """Return True iff all 3 REST endpoints return HTTP 304 Not Modified."""
    etags = entry.get("etags")
    if not isinstance(etags, Mapping):
        return False
    head_branch = str(entry.get("head_branch") or "")
    head_sha = str(entry.get("head_sha") or "")
    endpoints = _pr_conditional_endpoints(
        candidate.repository_slug,
        head_branch,
        candidate.target_branch,
        head_sha,
    )
    if len(endpoints) != 3:
        return False
    for key, endpoint in endpoints:
        stored_etag = str(etags.get(key) or "").strip()
        if not stored_etag:
            return False
        state, _ = _probe_rest_endpoint_etag(
            runner, endpoint, root=root, etag=stored_etag
        )
        if state != "not_modified":
            return False
    return True


def _seed_waiting_etags(
    candidate: "TaskCandidate",
    pr: Mapping[str, Any],
    runner: CommandRunner,
    *,
    root: Path = ROOT,
) -> dict[str, str] | None:
    """Fetch initial ETags and verify REST bodies match the GraphQL PR snapshot."""
    if missing_pr_safety_fields(pr):
        return None
    head_branch = str(pr.get("headRefName") or resolve_authoritative_head_branch(candidate))
    head_sha = str(pr.get("headRefOid") or "").strip().lower()
    if not review_gate.OID_RE.fullmatch(head_sha):
        return None
    endpoints = _pr_conditional_endpoints(
        candidate.repository_slug,
        head_branch,
        candidate.target_branch,
        head_sha,
    )
    if len(endpoints) != 3:
        return None
    seeded: dict[str, str] = {}
    bodies: dict[str, Any] = {}
    for key, endpoint in endpoints:
        state, new_etag, body = _probe_rest_endpoint_with_body(
            runner, endpoint, root=root, parse_json_body=True
        )
        if state != "modified" or not new_etag:
            return None
        seeded[key] = new_etag
        bodies[key] = body
    if not _rest_bodies_match_pr(
        candidate,
        pr,
        bodies.get("pulls_list_etag"),
        bodies.get("check_runs_etag"),
        bodies.get("commit_status_etag"),
    ):
        return None
    return seeded


class PrObservationCache:
    """Bounded cross-run observation cache for waiting PRs and workflow IDs.

    Safety invariants:
      - Never used by ``revalidate_before_merge`` (always ``bypass_cache=True``
        and ``bypass_workflow_cache=True``).
      - A cached waiting PR is reused ONLY when all three REST conditional GETs
        (check-runs, commit status, pulls list) return HTTP 304 Not Modified,
        AND initial ETag seeding verified REST response bodies matched the PR.
      - Conditional 304 hits never extend the original snapshot ``cached_at`` TTL.
      - Any merge invalidates every cached entry targeting the same ``(repo, branch)``.
      - Never stores tokens or credentials; enforces entry count, workflow-ID
        count, byte size, and retention caps before atomic replacement (including
        on idle ``save()`` calls).
    """

    def __init__(self, path: Path | None = None, *, now_fn: Any = None) -> None:
        self.path = path
        self._now_fn = now_fn or time.time
        self.entries: dict[str, dict[str, Any]] = {}
        self.workflow_ids: dict[str, dict[str, Any]] = {}
        self._dirty = False
        self._last_hit_key: str | None = None
        self._pass_states: dict[str, dict[str, Any]] = {}
        if self.path is not None:
            self._load()

    def _now(self) -> float:
        return float(self._now_fn())

    def _cache_key(self, candidate: "TaskCandidate") -> str:
        slug = normalize_github_repo_slug(candidate.repository_slug).casefold()
        return f"{slug}::{candidate.task_id}"

    @staticmethod
    def task_fingerprint(candidate: "TaskCandidate") -> str:
        raw = candidate.raw_task if isinstance(candidate.raw_task, Mapping) else {}
        delivery = raw.get("delivery_binding") if isinstance(raw.get("delivery_binding"), Mapping) else {}
        review = raw.get("review_binding") if isinstance(raw.get("review_binding"), Mapping) else {}
        payload = {
            "status": str(raw.get("status") or ""),
            "generation": raw.get("generation", 1),
            "owner": str(candidate.owner or ""),
            "reviewer": str(candidate.reviewer or ""),
            "target_branch": str(candidate.target_branch or ""),
            "head_branch": resolve_authoritative_head_branch(candidate),
            "delivery_pr": delivery.get("pr") if "pr" in delivery else delivery.get("pr_number"),
            "delivery_head": str(delivery.get("head_sha") or "").strip().lower(),
            "review_pr": review.get("pr") if "pr" in review else review.get("pr_number"),
            "review_head": str(review.get("head_sha") or "").strip().lower(),
        }
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    def _load(self) -> None:
        if self.path is None or self.path.is_symlink() or not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError):
            return
        if not isinstance(raw, Mapping) or raw.get("schema") != PR_CACHE_SCHEMA:
            return
        dropped = False
        entries = raw.get("entries")
        if isinstance(entries, Mapping):
            cleaned_entries: dict[str, dict[str, Any]] = {}
            for k, v in entries.items():
                if (
                    isinstance(v, Mapping)
                    and _safe_cache_timestamp(v.get("cached_at")) is not None
                    and isinstance(v.get("pr"), Mapping)
                    and isinstance(v.get("etags"), Mapping)
                ):
                    cleaned_entries[str(k)] = dict(v)
                else:
                    dropped = True
            self.entries = cleaned_entries
        elif entries is not None:
            dropped = True
        workflow_ids = raw.get("workflow_ids")
        if isinstance(workflow_ids, Mapping):
            cleaned_wfs: dict[str, dict[str, Any]] = {}
            for k, v in workflow_ids.items():
                wf_id = str(v.get("workflow_id") or "").strip() if isinstance(v, Mapping) else ""
                if (
                    isinstance(v, Mapping)
                    and wf_id.isdigit()
                    and _safe_cache_timestamp(v.get("cached_at")) is not None
                ):
                    cleaned_wfs[str(k)] = {"workflow_id": wf_id, "cached_at": float(v["cached_at"])}
                else:
                    dropped = True
            self.workflow_ids = cleaned_wfs
        elif workflow_ids is not None:
            dropped = True
        if dropped:
            self._dirty = True

    def begin_candidate_pass(self, candidate: "TaskCandidate") -> None:
        self._pass_states[self._cache_key(candidate)] = {
            "from_cache": False,
            "live_pr": None,
            "already_recorded": False,
        }

    def record_live_observation(self, candidate: "TaskCandidate", pr: Mapping[str, Any]) -> None:
        state = self._pass_states.get(self._cache_key(candidate))
        if state is not None:
            state["live_pr"] = dict(pr)

    def mark_waiting_recorded(self, candidate: "TaskCandidate") -> None:
        state = self._pass_states.get(self._cache_key(candidate))
        if state is not None:
            state["already_recorded"] = True

    def finalize_candidate_pass(
        self,
        candidate: "TaskCandidate",
        result: "IntegrationResult",
        runner: CommandRunner,
        *,
        root: Path,
    ) -> None:
        """Seed waiting ETags on fresh waiting returns (including PR #9399 full-CI waits)."""
        state = self._pass_states.pop(self._cache_key(candidate), None)
        if not state or result.action != "waiting":
            return
        if state["from_cache"] or state["already_recorded"]:
            return
        if result.behind_route is not None:
            return
        live_pr = state.get("live_pr")
        if not isinstance(live_pr, Mapping):
            return
        detail = str(result.detail or "")
        safe_wait = any(
            token in detail
            for token in (
                "checks are pending",
                "checks are empty",
                "Branch CI Gate",
                "full Branch CI",
            )
        )
        unsafe_wait = any(
            token in detail
            for token in (
                "failed to dispatch",
                "failed to re-dispatch",
                "failed final merge revalidation",
                "state is unknown",
                "cannot verify",
                "needs a refreshed head",
                "was refused",
            )
        )
        if not safe_wait or unsafe_wait:
            return
        seeded = _seed_waiting_etags(candidate, live_pr, runner, root=root)
        if seeded is not None:
            self.record_waiting_entry(
                candidate,
                live_pr,
                etags=seeded,
                waiting_kind="checks_pending",
            )

    def clear_last_hit(self) -> None:
        self._last_hit_key = None

    def mark_last_hit(self, candidate: "TaskCandidate") -> None:
        key = self._cache_key(candidate)
        self._last_hit_key = key
        state = self._pass_states.get(key)
        if state is not None:
            state["from_cache"] = True

    def consume_last_hit(self, candidate: "TaskCandidate") -> bool:
        key = self._cache_key(candidate)
        hit = self._last_hit_key == key
        self._last_hit_key = None
        return hit

    def get_entry(self, candidate: "TaskCandidate") -> dict[str, Any] | None:
        entry = self.entries.get(self._cache_key(candidate))
        return dict(entry) if isinstance(entry, Mapping) else None

    def get_waiting_entry(self, candidate: "TaskCandidate") -> dict[str, Any] | None:
        key = self._cache_key(candidate)
        entry = self.entries.get(key)
        if not isinstance(entry, Mapping):
            return None
        cached_at = _safe_cache_timestamp(entry.get("cached_at"))
        if cached_at is None:
            return None
        if self._now() - cached_at > PR_CACHE_WAITING_TTL_SECONDS:
            return None
        if entry.get("task_fingerprint") != self.task_fingerprint(candidate):
            return None
        if entry.get("target_branch") != candidate.target_branch:
            return None
        pr_obj = entry.get("pr")
        if not isinstance(pr_obj, Mapping) or missing_pr_safety_fields(pr_obj):
            return None
        if not isinstance(entry.get("etags"), Mapping):
            return None
        return dict(entry)

    def update_gate_check(
        self,
        candidate: "TaskCandidate",
        *,
        gate_checked_at: float,
        gate_detail: str,
    ) -> None:
        """Update canonical gate wait metadata without extending ``cached_at`` TTL."""
        key = self._cache_key(candidate)
        entry = self.entries.get(key)
        if not isinstance(entry, Mapping):
            return
        entry["gate_checked_at"] = float(gate_checked_at)
        entry["gate_detail"] = gate_detail
        self._dirty = True
        self.mark_waiting_recorded(candidate)

    def record_waiting_entry(
        self,
        candidate: "TaskCandidate",
        pr: Mapping[str, Any],
        *,
        etags: Mapping[str, str],
        waiting_kind: str,
        gate_checked_at: float | None = None,
        gate_detail: str = "",
        is_required_map: Mapping[tuple[str, str], bool] | None = None,
    ) -> None:
        head_sha = str(pr.get("headRefOid") or "").strip().lower()
        head_branch = str(pr.get("headRefName") or resolve_authoritative_head_branch(candidate))
        serialized_req = None
        if is_required_map is not None:
            serialized_req = {
                f"{t}::{n}": bool(v) for (t, n), v in is_required_map.items()
            }
        else:
            existing = self.entries.get(self._cache_key(candidate))
            if (
                isinstance(existing, Mapping)
                and existing.get("head_sha") == head_sha
                and isinstance(existing.get("is_required_map"), Mapping)
            ):
                serialized_req = dict(existing["is_required_map"])
        self.entries[self._cache_key(candidate)] = {
            "repository_slug": normalize_github_repo_slug(candidate.repository_slug),
            "target_branch": candidate.target_branch,
            "head_branch": head_branch,
            "head_sha": head_sha,
            "task_fingerprint": self.task_fingerprint(candidate),
            "cached_at": self._now(),
            "waiting_kind": waiting_kind,
            "gate_checked_at": gate_checked_at,
            "gate_detail": gate_detail,
            "rollup_fingerprint": _rollup_fingerprint(pr.get("statusCheckRollup")),
            "etags": {str(k): str(v) for k, v in etags.items()},
            "pr": dict(pr),
            "is_required_map": serialized_req,
        }
        self._dirty = True
        self.mark_waiting_recorded(candidate)

    def evict_task(self, candidate: "TaskCandidate") -> None:
        if self.entries.pop(self._cache_key(candidate), None) is not None:
            self._dirty = True

    def invalidate_target_branch(self, repository_slug: str, target_branch: str) -> None:
        slug = normalize_github_repo_slug(repository_slug).casefold()
        drop_keys = [
            key
            for key, entry in self.entries.items()
            if normalize_github_repo_slug(str(entry.get("repository_slug") or "")).casefold()
            == slug
            and str(entry.get("target_branch") or "") == target_branch
        ]
        for key in drop_keys:
            self.entries.pop(key, None)
            self._dirty = True

    def _workflow_cache_key(
        self, repository_slug: str, workflow: str | None = None
    ) -> str:
        slug = normalize_github_repo_slug(repository_slug).casefold()
        if not slug:
            return ""
        wf = str(workflow or "").strip().casefold()
        if not wf or wf == WORKFLOW_KEY_CANONICAL_REVIEW_GATE:
            return slug
        return f"{slug}::{wf}"

    def _valid_cached_workflow_id(self, key: str) -> str | None:
        rec = self.workflow_ids.get(key)
        if not isinstance(rec, Mapping):
            return None
        cached_at = _safe_cache_timestamp(rec.get("cached_at"))
        if cached_at is None:
            return None
        if self._now() - cached_at > PR_CACHE_WORKFLOW_ID_TTL_SECONDS:
            return None
        wf_id = str(rec.get("workflow_id") or "").strip()
        if not wf_id.isdigit():
            return None
        return wf_id

    def get_workflow_id(
        self, repository_slug: str, *, workflow: str | None = None
    ) -> str | None:
        key = self._workflow_cache_key(repository_slug, workflow)
        if not key:
            return None
        wf_id = self._valid_cached_workflow_id(key)
        if wf_id is None:
            return None
        wf_norm = str(workflow or "").strip().casefold()
        if wf_norm == WORKFLOW_KEY_BRANCH_CI:
            canonical_slug = normalize_github_repo_slug(repository_slug).casefold()
            canonical_id = self._valid_cached_workflow_id(canonical_slug)
            if canonical_id is not None and canonical_id == wf_id:
                return None
        return wf_id

    def set_workflow_id(
        self,
        repository_slug: str,
        workflow_id: str,
        *,
        workflow: str | None = None,
    ) -> None:
        key = self._workflow_cache_key(repository_slug, workflow)
        wf_id = str(workflow_id or "").strip()
        if not key or not wf_id.isdigit():
            return
        canonical_slug = normalize_github_repo_slug(repository_slug).casefold()
        wf_norm = str(workflow or "").strip().casefold()
        if wf_norm == WORKFLOW_KEY_BRANCH_CI:
            canonical_id = self._valid_cached_workflow_id(canonical_slug)
            if canonical_id is not None and canonical_id == wf_id:
                return
        elif not wf_norm or wf_norm == WORKFLOW_KEY_CANONICAL_REVIEW_GATE:
            branch_ci_key = f"{canonical_slug}::{WORKFLOW_KEY_BRANCH_CI}"
            branch_ci_rec = self.workflow_ids.get(branch_ci_key)
            if (
                isinstance(branch_ci_rec, Mapping)
                and str(branch_ci_rec.get("workflow_id") or "").strip() == wf_id
            ):
                self.workflow_ids.pop(branch_ci_key, None)
        self.workflow_ids[key] = {"workflow_id": wf_id, "cached_at": self._now()}
        self._dirty = True

    def evict_workflow_id(
        self, repository_slug: str, *, workflow: str | None = None
    ) -> None:
        key = self._workflow_cache_key(repository_slug, workflow)
        if key and self.workflow_ids.pop(key, None) is not None:
            self._dirty = True

    def get_is_required_map(
        self,
        repository_slug: str,
        number: int,
        head_sha: str,
        rollup_keys: Sequence[tuple[str, str]],
    ) -> dict[tuple[str, str], bool] | None:
        slug = normalize_github_repo_slug(repository_slug).casefold()
        norm_head = str(head_sha or "").strip().lower()
        for entry in self.entries.values():
            if not isinstance(entry, Mapping):
                continue
            if (
                normalize_github_repo_slug(str(entry.get("repository_slug") or "")).casefold()
                != slug
            ):
                continue
            pr = entry.get("pr")
            if not isinstance(pr, Mapping) or pr_number(pr) != number:
                continue
            if str(entry.get("head_sha") or "") != norm_head:
                continue
            cached_at = _safe_cache_timestamp(entry.get("cached_at"))
            if cached_at is None or self._now() - cached_at > PR_CACHE_WAITING_TTL_SECONDS:
                continue
            raw_map = entry.get("is_required_map")
            if not isinstance(raw_map, Mapping):
                return None
            parsed: dict[tuple[str, str], bool] = {}
            for k, v in raw_map.items():
                if "::" in str(k) and isinstance(v, bool):
                    t, n = str(k).split("::", 1)
                    parsed[(t, n)] = v
            if all(rk in parsed for rk in rollup_keys):
                return parsed
        return None

    def set_is_required_map(
        self,
        repository_slug: str,
        number: int,
        head_sha: str,
        is_req_map: Mapping[tuple[str, str], bool],
    ) -> None:
        if not is_req_map:
            return
        slug = normalize_github_repo_slug(repository_slug).casefold()
        norm_head = str(head_sha or "").strip().lower()
        serialized = {f"{t}::{n}": bool(v) for (t, n), v in is_req_map.items()}
        for entry in self.entries.values():
            if (
                normalize_github_repo_slug(str(entry.get("repository_slug") or "")).casefold()
                == slug
                and isinstance(entry.get("pr"), Mapping)
                and pr_number(entry["pr"]) == number
                and str(entry.get("head_sha") or "") == norm_head
            ):
                entry["is_required_map"] = serialized
                self._dirty = True

    def _has_expired_or_over_cap(self) -> bool:
        now = self._now()
        if len(self.entries) > PR_CACHE_MAX_ENTRIES:
            return True
        if len(self.workflow_ids) > PR_CACHE_MAX_WORKFLOW_IDS:
            return True
        for v in self.entries.values():
            ts = _safe_cache_timestamp(v.get("cached_at")) if isinstance(v, Mapping) else None
            if ts is None or (now - ts) > PR_CACHE_ENTRY_RETENTION_SECONDS:
                return True
        for v in self.workflow_ids.values():
            ts = _safe_cache_timestamp(v.get("cached_at")) if isinstance(v, Mapping) else None
            if ts is None or (now - ts) > PR_CACHE_WORKFLOW_ID_TTL_SECONDS:
                return True
        if self.path is not None and not self.path.is_symlink() and self.path.is_file():
            try:
                if self.path.stat().st_size > PR_CACHE_MAX_BYTES:
                    return True
            except OSError:
                pass
        return False

    def _prune_and_encode(self) -> bytes:
        now = self._now()
        valid_entries: dict[str, dict[str, Any]] = {}
        for k, v in self.entries.items():
            ts = _safe_cache_timestamp(v.get("cached_at")) if isinstance(v, Mapping) else None
            if ts is not None and (now - ts) <= PR_CACHE_ENTRY_RETENTION_SECONDS:
                valid_entries[k] = v
        self.entries = valid_entries

        valid_wfs: dict[str, dict[str, Any]] = {}
        for k, v in self.workflow_ids.items():
            ts = _safe_cache_timestamp(v.get("cached_at")) if isinstance(v, Mapping) else None
            if ts is not None and (now - ts) <= PR_CACHE_WORKFLOW_ID_TTL_SECONDS:
                valid_wfs[k] = v
        self.workflow_ids = valid_wfs

        if len(self.entries) > PR_CACHE_MAX_ENTRIES:
            ordered = sorted(
                self.entries.items(),
                key=lambda item: _safe_cache_timestamp(item[1].get("cached_at")) or 0.0,
                reverse=True,
            )[:PR_CACHE_MAX_ENTRIES]
            self.entries = dict(ordered)

        if len(self.workflow_ids) > PR_CACHE_MAX_WORKFLOW_IDS:
            ordered_wfs = sorted(
                self.workflow_ids.items(),
                key=lambda item: _safe_cache_timestamp(item[1].get("cached_at")) or 0.0,
                reverse=True,
            )[:PR_CACHE_MAX_WORKFLOW_IDS]
            self.workflow_ids = dict(ordered_wfs)

        def _dump() -> bytes:
            payload = {
                "schema": PR_CACHE_SCHEMA,
                "updated_at": now,
                "workflow_ids": self.workflow_ids,
                "entries": self.entries,
            }
            return (
                json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
            ).encode("utf-8")

        encoded = _dump()
        while len(encoded) > PR_CACHE_MAX_BYTES and self.entries:
            oldest_key = min(
                self.entries,
                key=lambda k: _safe_cache_timestamp(self.entries[k].get("cached_at")) or 0.0,
            )
            self.entries.pop(oldest_key, None)
            encoded = _dump()
        while len(encoded) > PR_CACHE_MAX_BYTES and self.workflow_ids:
            oldest_wf = min(
                self.workflow_ids,
                key=lambda k: _safe_cache_timestamp(self.workflow_ids[k].get("cached_at")) or 0.0,
            )
            self.workflow_ids.pop(oldest_wf, None)
            encoded = _dump()
        return encoded

    def save(self) -> None:
        if self.path is None:
            return
        if not self._dirty and not self._has_expired_or_over_cap():
            return
        encoded = self._prune_and_encode()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{self.path.name}.", suffix=".tmp", dir=self.path.parent
            )
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(encoded)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.chmod(tmp_path, 0o600)
                os.replace(tmp_path, self.path)
            finally:
                if tmp_path.exists():
                    tmp_path.unlink()
            self._dirty = False
        except OSError as exc:
            print(
                f"auto-integrator: PR observation cache write failed: {exc}",
                file=sys.stderr,
            )


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return default
    return json.loads(text)


def load_settings(path: Path | None = None, *, status_root: Path | None = None) -> Settings:
    if path is None:
        root = review_gate.resolve_status_root(status_root)
        status_config = root / ".orchestrator" / "config.json"
        path = status_config if status_config.exists() else DEFAULT_CONFIG
    config = load_json(path, {})
    if not isinstance(config, dict):
        config = {}
    workflow = config.get("branch_workflow") or {}
    if not isinstance(workflow, dict):
        workflow = {}
    auto = workflow.get("auto_integrator") or config.get("auto_integrator") or {}
    if not isinstance(auto, dict):
        auto = {}

    dev_branch = str(auto.get("dev_branch") or workflow.get("dev_branch") or DEFAULT_DEV_BRANCH)
    task_prefix = str(auto.get("task_branch_prefix") or workflow.get("task_branch_prefix") or DEFAULT_TASK_PREFIX)
    raw_lock = str(auto.get("lock_file") or DEFAULT_LOCK)
    lock_path = Path(raw_lock)
    if not lock_path.is_absolute():
        root = review_gate.resolve_status_root(status_root)
        if (root / ".orchestrator").exists():
            lock_path = root / lock_path
        else:
            lock_path = ROOT / lock_path
    smoke = auto.get("smoke_commands") or ()
    if isinstance(smoke, str):
        smoke_commands = (smoke,)
    else:
        smoke_commands = tuple(str(item) for item in smoke if str(item).strip())
    merge_method = str(auto.get("merge_method") or DEFAULT_MERGE_METHOD).strip().lower()
    if merge_method != DEFAULT_MERGE_METHOD:
        raise ValueError(
            "Governed auto integration requires merge commits; "
            "squash and rebase merges do not preserve the reviewed head"
        )
    status_identity_sha256 = None
    try:
        status_identity_sha256 = str(
            orchestrator_common.canonical_task_state_identity(config).get("identity_sha256")
            or ""
        ) or None
    except (KeyError, RuntimeError, ValueError):
        pass
    return Settings(
        dev_branch=dev_branch,
        task_branch_prefix=task_prefix,
        lock_path=lock_path,
        max_tasks_per_run=int(auto.get("max_tasks_per_run") or 2),
        smoke_commands=smoke_commands,
        unblock_owner=str(auto.get("unblock_owner") or "").strip() or None,
        unblock_reviewer=str(auto.get("unblock_reviewer") or "").strip() or None,
        status_identity_sha256=status_identity_sha256,
    )


def resolve_execute_authority(
    live_config_path: Path,
    runner: CommandRunner,
    *,
    command_root: Path = ROOT,
) -> tuple[Path, Path, Settings, dict[str, Any]]:
    """Bind live execution to one promoted command runtime and status plane."""

    requested = live_config_path.expanduser().absolute()
    if requested.is_symlink() or not requested.is_file():
        raise ExecuteAuthorityError(
            f"live supervisor config must be a regular non-symlink file: {requested}"
        )
    config_path = requested.resolve()
    try:
        payload = load_json(config_path, {})
    except (OSError, json.JSONDecodeError) as exc:
        raise ExecuteAuthorityError(f"cannot read live supervisor config: {exc}") from exc
    if not isinstance(payload, dict):
        raise ExecuteAuthorityError("live supervisor config must be a JSON object")

    watchdog = payload.get("watchdog")
    command = watchdog.get("supervisor_command") if isinstance(watchdog, Mapping) else None
    if not isinstance(command, list) or not all(isinstance(item, str) for item in command):
        raise ExecuteAuthorityError("live config watchdog.supervisor_command is missing")
    supervisor_entries = [
        Path(item) for item in command if Path(item).name == "supervisor.py"
    ]
    if len(supervisor_entries) != 1 or not supervisor_entries[0].is_absolute():
        raise ExecuteAuthorityError(
            "live watchdog must name exactly one absolute supervisor.py"
        )
    promoted_root = supervisor_entries[0].parent.parent.resolve()
    actual_root = command_root.resolve()
    expected_supervisor = actual_root / ".orchestrator" / "supervisor.py"
    if promoted_root != actual_root or supervisor_entries[0].resolve() != expected_supervisor:
        raise ExecuteAuthorityError(
            f"auto-integrator command root is not the promoted watchdog root ({actual_root} != {promoted_root})"
        )
    config_indexes = [index for index, item in enumerate(command) if item == "--config"]
    if len(config_indexes) != 1 or config_indexes[0] + 1 >= len(command):
        raise ExecuteAuthorityError("live watchdog must bind exactly one --config path")
    watchdog_config = Path(command[config_indexes[0] + 1]).expanduser()
    if not watchdog_config.is_absolute() or watchdog_config.resolve() != config_path:
        raise ExecuteAuthorityError(
            "auto-integrator live config differs from watchdog --config authority"
        )

    head_proc = runner.run(["git", "rev-parse", "HEAD"], cwd=actual_root, check=False)
    head = head_proc.stdout.strip().lower()
    if (
        head_proc.returncode != 0
        or not review_gate.OID_RE.fullmatch(head)
        or actual_root.name.lower() != head
    ):
        raise ExecuteAuthorityError(
            f"promoted command runtime must be versioned as command-runtimes/<HEAD> ({actual_root.name} != {head or 'missing'})"
        )

    paths = payload.get("paths")
    raw_status = paths.get("status_file") if isinstance(paths, Mapping) else None
    status_file = Path(str(raw_status or "")).expanduser()
    if not status_file.is_absolute() or status_file.name != "ai-status.json":
        raise ExecuteAuthorityError(
            "live config paths.status_file must be an absolute canonical ai-status.json"
        )
    if status_file.is_symlink() or not status_file.is_file():
        raise ExecuteAuthorityError(
            f"canonical status file must be a regular non-symlink file: {status_file}"
        )
    status_file = status_file.resolve()
    status_root = status_file.parent
    settings = load_settings(config_path, status_root=status_root)
    canonical_lock = (status_root / DEFAULT_LOCK).resolve()
    if settings.lock_path.resolve() != canonical_lock:
        raise ExecuteAuthorityError(
            f"live auto-integrator lock must be canonical ({settings.lock_path} != {canonical_lock})"
        )
    try:
        orchestrator_common.validate_review_bridge_policy(payload)
    except (ValueError, TypeError) as exc:
        raise ExecuteAuthorityError(
            f"live supervisor config has invalid review bridge policy: {exc}"
        ) from exc
    settings = Settings(**{**settings.__dict__, "command_runtime_sha": head})
    return status_file, status_root, settings, payload


def integration_candidates(
    state: Mapping[str, Any],
    *,
    config: Mapping[str, Any] | None = None,
    task_branch_prefix: str = DEFAULT_TASK_PREFIX,
    only_task_id: str | None = None,
    status_root: Path | None = None,
) -> list[TaskCandidate]:
    """Select rows that the canonical runner may evaluate under its lock.

    Review-before-merge rows enter only after exact-head approval. The legacy
    merge-then-review lane enters while active because its PR helper no longer
    grants merge authority directly. Policy resolution here is only a narrow
    admission filter; ``ReviewGate`` resolves the same canonical row again
    against the live PR immediately before any merge operation.
    """

    tasks = state.get("tasks") if isinstance(state.get("tasks"), list) else []
    candidates: list[tuple[int, TaskCandidate]] = []
    config_dict = dict(config) if isinstance(config, Mapping) else {}
    resolved_status_root = review_gate.resolve_status_root(status_root)
    paths = dict(config_dict.get("paths") or {})
    paths["status_file"] = str((resolved_status_root / "ai-status.json").resolve())
    config_dict["paths"] = paths

    for raw in tasks:
        if not isinstance(raw, Mapping):
            continue
        task_id = str(raw.get("id") or "").strip()
        if not task_id or (only_task_id and task_id != only_task_id):
            continue
        status = str(raw.get("status") or "").strip().lower()
        is_review_approved = status == "review_approved"
        contract = review_gate.contract_from_task_row(raw)
        is_active_merge_then_review = (
            status in {"in_progress", "review"}
            and contract.policy == review_gate.POLICY_MERGE_THEN_REVIEW
            and contract.declaration_honored
        )
        if not (is_review_approved or is_active_merge_then_review):
            continue
        # DTG-INT-01: a row already carrying a matching integration_receipt
        # for its current identity has already landed; skip it before any
        # GitHub/ancestry work so the cron stops re-evaluating it forever.
        if integration_receipt.integration_receipt_consumes_candidate(raw, config=config_dict):
            continue
        owner = str(raw.get("owner") or "").strip()
        reviewer = str(raw.get("reviewer") or "").strip()
        if not owner or not reviewer:
            continue

        scope_error = None
        repo_id = "pantheon"
        repo_slug = "ajoe734/pantheon"
        repo_root = ROOT
        target_branch = DEFAULT_DEV_BRANCH
        dedicated_integration_path = False

        try:
            repo_id = multi_repo_registry.validate_task_repository_scope(config_dict, raw)
            resolved_repo = multi_repo_registry.resolve_repository(config_dict, repo_id)
            repo_slug = str(resolved_repo.get("repo") or "").strip()
            if not repo_slug:
                scope_error = f"Repository `{repo_id}` has no configured GitHub slug"
            target_branch = (
                str(resolved_repo.get("default_branch") or DEFAULT_DEV_BRANCH).strip()
                or DEFAULT_DEV_BRANCH
            )
            integration_path_raw = str(
                resolved_repo.get("integration_path") or ""
            ).strip()
            dedicated_integration_path = bool(integration_path_raw)
            if integration_path_raw:
                configured_path = Path(integration_path_raw).expanduser()
                if not configured_path.is_absolute():
                    scope_error = (
                        f"Repository `{repo_id}` integration_path must be absolute"
                    )
                    configured_path = None
            else:
                configured_path = multi_repo_registry.repository_configured_local_path(
                    config_dict, repo_id
                )
            if configured_path is None:
                if scope_error is None:
                    scope_error = (
                        f"Repository `{repo_id}` has no configured integration_path "
                        "or local_path"
                    )
            else:
                repo_root = configured_path.resolve(strict=False)
        except (ValueError, RuntimeError) as exc:
            scope_error = str(exc)

        candidates.append(
            (
                0 if is_review_approved else 1,
                TaskCandidate(
                    task_id=task_id,
                    title=str(raw.get("title") or task_id).strip(),
                    owner=owner,
                    reviewer=reviewer,
                    branch=f"{task_branch_prefix}{task_id}",
                    repository_id=repo_id,
                    repository_slug=repo_slug,
                    repository_root=repo_root,
                    target_branch=target_branch,
                    dedicated_integration_path=dedicated_integration_path,
                    scope_error=scope_error,
                    raw_task=dict(raw),
                ),
            )
        )
    # Exact-head approvals are already waiting to land, so they cannot be
    # starved by an earlier active merge-then-review row whose PR is not open
    # yet. Python's stable sort preserves canonical row order within each lane.
    candidates.sort(key=lambda item: item[0])
    return [candidate for _, candidate in candidates]


def normalize_state(value: Any) -> str:
    return str(value or "").strip().upper().replace("-", "_")


def post_merge_task_handoff(candidate: TaskCandidate) -> str:
    status = str(candidate.raw_task.get("status") or "").strip().lower()
    if not status or status == "review_approved":
        operator_acceptance = candidate.raw_task.get("operator_acceptance")
        if isinstance(operator_acceptance, Mapping) and str(
            operator_acceptance.get("mode") or ""
        ).strip() == "operator_exact_head":
            return (
                f"left {candidate.task_id} in review_approved for Human/Ops exact-head "
                "closeout (no owner finalization)"
            )
        return (
            f"left {candidate.task_id} in review_approved for owner finalization"
        )
    return (
        f"left {candidate.task_id} at canonical status {status} "
        "for post-merge review/finalization"
    )


def is_active_merge_then_review(candidate: TaskCandidate) -> bool:
    status = str(candidate.raw_task.get("status") or "").strip().lower()
    contract = review_gate.contract_from_task_row(candidate.raw_task)
    return (
        status in {"in_progress", "review"}
        and contract.policy == review_gate.POLICY_MERGE_THEN_REVIEW
        and contract.declaration_honored
    )


def result_consumes_run_capacity(
    candidate: TaskCandidate, result: IntegrationResult
) -> bool:
    """Count actionable work, not observations that cannot mutate this pass."""

    del candidate
    return result.action in {"merged", "would_merge"}


def normalize_github_repo_slug(value: str | None) -> str:
    candidate = str(value or "").strip()
    if not candidate:
        return ""
    candidate = candidate.removesuffix(".git")
    if candidate.startswith("git@github.com:"):
        candidate = candidate[len("git@github.com:") :]
    elif candidate.startswith("ssh://git@github.com/"):
        candidate = candidate[len("ssh://git@github.com/") :]
    elif candidate.startswith("https://github.com/"):
        candidate = candidate[len("https://github.com/") :]
    elif candidate.startswith("http://github.com/"):
        candidate = candidate[len("http://github.com/") :]
    return candidate.strip("/")


def check_name(item: Mapping[str, Any]) -> str:
    for key in ("name", "context", "workflowName"):
        value = item.get(key)
        if value:
            return str(value)
    return "unnamed-check"


def is_check_required(item: Mapping[str, Any]) -> bool | None:
    """Classify data-driven requiredness of a check item.

    Returns:
      True if positively identified as required;
      False if positively identified as non-required (diagnostic);
      None if requiredness is missing or ambiguous (fails closed as required).
    """
    for key in ("isRequired", "is_required"):
        if key in item:
            value = item.get(key)
            if isinstance(value, bool):
                return value
    return None


def _is_cancelled_only(item: Mapping[str, Any]) -> bool:
    status = normalize_state(item.get("status"))
    if status and status != "COMPLETED":
        return False
    values = {
        normalize_state(item.get("conclusion")),
        normalize_state(item.get("state")),
    } - {""}
    return bool(values) and values <= {"CANCELLED", "CANCELED"}


def is_ignorable_diagnostic(
    item: Mapping[str, Any],
    *,
    review_bridge_is_required: bool = True,
    required_contexts: Sequence[str] | frozenset[str] = (),
) -> bool:
    """Return true only for an explicitly optional, known diagnostic issuer.

    GitHub's ``isRequired`` describes branch-protection requirements, not
    whether a check is merely diagnostic. Some substantive Branch CI jobs are
    intentionally optional, so requiredness alone must never downgrade their
    failures. The workflow provenance is therefore a second mandatory input.
    Declared required contexts can never be ignored as diagnostic.
    """

    name = check_name(item)
    if name in required_contexts:
        return False

    if (
        not review_bridge_is_required
        and name == github_review_bridge.CANONICAL_REVIEW_CONTEXT
    ):
        return True

    if is_check_required(item) is not False:
        return False
    workflow_name = str(item.get("workflowName") or "").strip()
    if workflow_name in IGNORABLE_DIAGNOSTIC_WORKFLOWS:
        return True
    # The canonical-review metadata publisher is optional and only mirrors the
    # authoritative canonical context; its cancellation (superseded run) is not
    # substantive CI. Ignore only cancellation of this job in a recognized publisher workflow.
    if (
        name == CANONICAL_REVIEW_PUBLISHER_CHECK
        and workflow_name in CANONICAL_REVIEW_PUBLISHER_WORKFLOWS
    ):
        return _is_cancelled_only(item)
    # The Branch CI Gate docs-only classifier is optional and fail-open:
    # whether it records docs_only=false or is cancelled with an empty output,
    # Smoke acceptance (which does not depend on docs-only) and every Service
    # suites leg run full checks, and the required Service suites aggregator
    # rejects any skipped leg unless DOCS_ONLY == 'true'. Ignore only a
    # positively identified optional CheckRun cancellation from Branch CI Gate.
    typename = item.get("__typename")
    explicit_name = str(item.get("name") or "").strip()
    if (
        typename == "CheckRun"
        and explicit_name == BRANCH_CI_DOCS_CLASSIFIER_CHECK
        and workflow_name in BRANCH_CI_DOCS_CLASSIFIER_WORKFLOWS
    ):
        return _is_cancelled_only(item)
    return False


def check_start_time(item: Mapping[str, Any]) -> str:
    """ISO start time of a run, or "" when absent or the zero placeholder."""

    raw = str(item.get("startedAt") or item.get("createdAt") or "")
    return "" if raw.startswith("0001") else raw


def _check_run_event(item: Mapping[str, Any]) -> str:
    """Return normalized GitHub Actions event name for a CheckRun, or ''."""
    for key in ("event", "workflowEvent"):
        raw = item.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip().lower()
    suite = item.get("checkSuite")
    if isinstance(suite, Mapping):
        wf_run = suite.get("workflowRun")
        if isinstance(wf_run, Mapping):
            raw = wf_run.get("event")
            if isinstance(raw, str) and raw.strip():
                return raw.strip().lower()
    return ""


def _check_run_workflow_run_id(item: Mapping[str, Any]) -> str:
    """Return GitHub Actions workflow run database ID for a CheckRun, or ''."""
    suite = item.get("checkSuite")
    if isinstance(suite, Mapping):
        wf_run = suite.get("workflowRun")
        if isinstance(wf_run, Mapping):
            raw_id = wf_run.get("databaseId")
            if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id > 0:
                return str(raw_id)
            if isinstance(raw_id, str) and raw_id.strip().isdigit():
                return raw_id.strip()
    url = str(item.get("detailsUrl") or "")
    match = _CHECK_RUN_ID_RE.search(url)
    return match.group(1) if match else ""


def latest_check_runs(rollup: Sequence[Any]) -> list[Any]:
    """Keep only the newest run per check identity and event/run scope.

    Different triggering events on the same SHA (e.g. ``push`` vs
    ``pull_request``) stay in separate groups so a later success on one event
    never masks an earlier failure on the other. When event metadata is absent
    but distinct workflow run IDs are present, each run ID keeps its own group
    (fail-closed). Undatable or tied runs within a group all stay.
    """

    groups: dict[tuple[str, ...], list[Any]] = {}
    for index, item in enumerate(rollup):
        key = (f"malformed-{index}",)
        if isinstance(item, Mapping):
            event = _check_run_event(item)
            run_id = _check_run_workflow_run_id(item)
            if event:
                scope = f"event:{event}"
            elif run_id:
                scope = f"run:{run_id}"
            else:
                scope = ""
            key = (
                str(item.get("__typename")),
                str(item.get("workflowName")),
                check_name(item),
                scope,
            )
        groups.setdefault(key, []).append(item)
    latest: list[Any] = []
    for runs in groups.values():
        times = [check_start_time(run) for run in runs]
        if "" in times or times.count(max(times)) > 1:
            latest.extend(runs)
        else:
            latest.append(runs[times.index(max(times))])
    return latest


def summarize_status_rollup(
    rollup: Any,
    *,
    review_bridge_is_required: bool = True,
    required_contexts: Sequence[str] = (),
) -> CheckSummary:
    required_set = frozenset(required_contexts)
    if not isinstance(rollup, list) or not rollup:
        if required_set:
            return CheckSummary("empty", 0, (), tuple(required_contexts), ())
        return CheckSummary("empty")
    failing: list[str] = []
    pending: list[str] = []
    ignored_diagnostic: list[str] = []
    successful_contexts: set[str] = set()
    successful_count = 0

    for item in latest_check_runs(rollup):
        if not isinstance(item, Mapping):
            pending.append("malformed-check")
            continue
        name = check_name(item)
        is_non_required_diagnostic = is_ignorable_diagnostic(
            item,
            review_bridge_is_required=review_bridge_is_required,
            required_contexts=required_set,
        )
        values = [
            normalize_state(item.get("conclusion")),
            normalize_state(item.get("state")),
            normalize_state(item.get("status")),
        ]
        values = [value for value in values if value]
        if any(value in FAILURE_VALUES for value in values):
            if is_non_required_diagnostic:
                ignored_diagnostic.append(name)
            else:
                failing.append(name)
            continue
        if any(value in PENDING_VALUES for value in values):
            if is_non_required_diagnostic:
                ignored_diagnostic.append(name)
            else:
                pending.append(name)
            continue
        if any(value in SUCCESS_VALUES for value in values):
            successful_count += 1
            if name in required_set:
                successful_contexts.add(name)
            continue
        # GitHub CheckRun often reports status=COMPLETED with a SUCCESS
        # conclusion. If conclusion is absent, treat COMPLETED as pending-ish
        # rather than silently green.
        if is_non_required_diagnostic:
            ignored_diagnostic.append(name)
        else:
            pending.append(name)

    for context in required_contexts:
        if context not in successful_contexts and context not in failing and context not in pending:
            pending.append(context)

    if failing:
        return CheckSummary("red", len(rollup), tuple(failing), tuple(pending), tuple(ignored_diagnostic))
    if pending:
        return CheckSummary("pending", len(rollup), (), tuple(pending), tuple(ignored_diagnostic))
    if ignored_diagnostic and successful_count == 0:
        return CheckSummary("pending", len(rollup), (), (), tuple(ignored_diagnostic))
    return CheckSummary("green", len(rollup), (), (), tuple(ignored_diagnostic))


def incomplete_rollup_checks(rollup: Any) -> list[str]:
    """Names of raw rollup entries still pending, ignoring latest_check_runs.

    A same-name run superseded by a later-started one can still be running
    while GitHub reports BLOCKED, so this reads every raw entry.
    """

    if not isinstance(rollup, list):
        return []
    names: list[str] = []
    for item in rollup:
        if not isinstance(item, Mapping):
            continue
        values = (
            normalize_state(item.get("conclusion")),
            normalize_state(item.get("state")),
            normalize_state(item.get("status")),
        )
        if any(value in PENDING_VALUES for value in values if value):
            name = check_name(item)
            if name not in names:
                names.append(name)
    return names


def is_canonical_review_gate_green(rollup: Any) -> bool:
    if not isinstance(rollup, list) or not rollup:
        return False
    seen_success = False
    for item in latest_check_runs(rollup):
        if not isinstance(item, Mapping):
            continue
        name = check_name(item)
        if name != github_review_bridge.CANONICAL_REVIEW_CONTEXT:
            continue
        values = [
            normalize_state(item.get("conclusion")),
            normalize_state(item.get("state")),
            normalize_state(item.get("status")),
        ]
        values = [value for value in values if value]
        if any(value in FAILURE_VALUES for value in values):
            return False
        if any(value in PENDING_VALUES for value in values):
            return False
        if any(value in SUCCESS_VALUES for value in values):
            seen_success = True
    return seen_success


def integration_status_rollup(
    rollup: Any,
    *,
    review_bridge_is_required: bool,
    required_contexts: Sequence[str] = (),
) -> CheckSummary:
    """Summarize checks enforcing presence and success of declared contexts."""

    return summarize_status_rollup(
        rollup,
        review_bridge_is_required=review_bridge_is_required,
        required_contexts=required_contexts,
    )


GATE_REDISPATCH_ACTIVE_STATUSES = frozenset(
    {"queued", "in_progress", "waiting", "pending", "requested"}
)
# A dispatched gate run still queued/in progress is trusted for this long; a
# run of any status dispatched more recently than the short interval is also
# trusted. Beyond that the integrator dispatches once more.
GATE_REDISPATCH_ACTIVE_MAX_AGE_SECONDS = 60 * 60
GATE_REDISPATCH_MIN_INTERVAL_SECONDS = 10 * 60
FULL_CI_REQUIRED_CONTEXTS = github_review_bridge.BRANCH_CI_REQUIRED_FULL_CONTEXTS
FULL_CI_REDISPATCH_MIN_INTERVAL_SECONDS = 10 * 60


def missing_full_ci_contexts(
    rollup: Any,
    required_contexts: Sequence[str] = (),
) -> list[str]:
    """Return full Branch CI required contexts that have not been reported yet."""

    required_set = frozenset(required_contexts)
    present: set[str] = set()
    if isinstance(rollup, list):
        for item in latest_check_runs(rollup):
            if isinstance(item, Mapping):
                name = check_name(item)
                if name:
                    present.add(name)
    return [
        ctx
        for ctx in FULL_CI_REQUIRED_CONTEXTS
        if ctx in required_set and ctx not in present
    ]


def _requires_pr_bound_full_ci(
    candidate: TaskCandidate,
    *,
    base: str,
    review_bridge_is_required: bool,
    required_contexts: Sequence[str],
) -> bool:
    """Return True when merge authority requires a PR+head-bound Branch CI Gate run."""

    if not review_bridge_is_required:
        return False
    if (candidate.repository_id or "pantheon") != "pantheon":
        return False
    if str(base or "").strip() != "dev":
        return False
    required_set = frozenset(required_contexts)
    return any(ctx in required_set for ctx in FULL_CI_REQUIRED_CONTEXTS)


FULL_CI_WORKFLOW_FILE = "branch-ci.yml"
FULL_CI_WORKFLOW_NAME = "Branch CI Gate"
FULL_CI_MERGE_PIN_JOB = "Pin dispatch merge base"
FULL_CI_MERGE_PIN_STEP = "Validate PR and pin merge base"
FULL_CI_MERGE_TREE_STEP = "Prepare merged PR tree"
# The required aggregate job never prepares a tree; one of its legs must. Only
# these exact job names count: an unknown or renamed job proves nothing.
FULL_CI_AGGREGATE_JOB = "Service suites"
FULL_CI_AGGREGATE_STEP = "Require every leg to succeed"
FULL_CI_PERSONA_CONTRACT_STEP = "Require Persona Owner Contract when path-matched"
FULL_CI_PERSONA_CONTRACT_LEG = "Persona Owner Contract / Persona provisioning owner contracts"
FULL_CI_DOCS_CLASSIFIER_JOB = "Classify docs-only change"
FULL_CI_PUBLISH_JOB = "Publish PR full CI status"
# Recovery budgets for one PR head: attempts of a publication-only failure, and
# attempts across runs that failed without proving anything about the tests.
FULL_CI_PUBLISH_MAX_ATTEMPTS = 4
FULL_CI_UNPROVEN_MAX_ATTEMPTS = 3
FULL_CI_GITHUB_MERGEABLE_STATES = frozenset({"CLEAN", "HAS_HOOKS", "UNSTABLE"})
FULL_CI_AGGREGATE_LEGS = frozenset(
    {
        "Service suites (postgres)",
        "Service suites (heavy installs)",
        "Service suites (runtime)",
        "Service suites (misc)",
        "Test inventory guard",
        "Test sweep (shard 0)",
        "Test sweep (shard 1)",
        "Test sweep (shard 2)",
        "Python packaging provision",
        "Research suite",
        "Persona Owner Contract / Persona provisioning owner contracts",
    }
)
FULL_CI_FAILED_CONCLUSIONS = frozenset({"failure", "timed_out"})


def has_full_ci_check_in_rollup(rollup: Any) -> bool:
    """Diagnostic-only check for Branch CI Gate legs in commit-SHA rollup.

    Commit-SHA status rollups are NOT PR-bound: another PR or push sharing the
    same SHA can leave matching check names. Never use this helper to skip
    PR-bound dispatch inspection or authorize a merge.
    """

    if not isinstance(rollup, list):
        return False
    for item in latest_check_runs(rollup):
        if not isinstance(item, Mapping):
            continue
        name = check_name(item)
        workflow_name = str(item.get("workflowName") or "").strip()
        if name in FULL_CI_REQUIRED_CONTEXTS:
            return True
        if workflow_name in github_review_bridge.BRANCH_CI_WORKFLOW_NAMES and (
            name == FULL_CI_MERGE_PIN_JOB
            or name in FULL_CI_AGGREGATE_LEGS
            or name == "Persona provisioning owner contracts"
            or name.startswith("Service suites")
            or name.startswith("Persona Owner Contract")
            or name.startswith("Test sweep")
        ):
            return True
    return False


_REST_RATE_LIMIT_403_RE = re.compile(
    r"\b(?:http\s+403|403\s+forbidden|status\s+403|rate\s+limit\s+exceeded|"
    r"secondary\s+rate\s+limit|abuse\s+detection)\b",
    re.IGNORECASE,
)

_BRANCH_CI_CHECK_SUITES_GRAPHQL_QUERY = """
query($owner: String!, $repo: String!, $oid: GitObjectID!) {
  repository(owner: $owner, name: $repo) {
    nameWithOwner
    object(oid: $oid) {
      ... on Commit {
        oid
        checkSuites(first: 50) {
          totalCount
          pageInfo { hasNextPage }
          nodes {
            id
            databaseId
            status
            conclusion
            createdAt
            updatedAt
            branch { name }
            repository { nameWithOwner }
            matchingPullRequests(first: 10) {
              totalCount
              pageInfo { hasNextPage }
              nodes {
                number
                headRefName
                headRefOid
                baseRefName
                repository { nameWithOwner }
                headRepository { nameWithOwner }
              }
            }
            workflowRun {
              databaseId
              event
              displayTitle
              runAttempt
              createdAt
              updatedAt
              workflow { databaseId name state }
              file { path }
            }
          }
        }
      }
    }
  }
}
"""

_BRANCH_CI_CHECK_SUITE_JOBS_GRAPHQL_QUERY = """
query($id: ID!) {
  node(id: $id) {
    ... on CheckSuite {
      id
      databaseId
      status
      conclusion
      commit { oid }
      workflowRun { databaseId runAttempt }
      checkRuns(first: 50, filterBy: {checkType: ALL}) {
        totalCount
        pageInfo { hasNextPage }
        nodes {
          databaseId
          name
          status
          conclusion
          detailsUrl
          steps(first: 80) {
            totalCount
            pageInfo { hasNextPage }
            nodes {
              name
              status
              conclusion
            }
          }
        }
      }
    }
  }
}
"""


def _is_rest_rate_limit_or_403(error: Exception | str) -> bool:
    text = str(error or "")
    return bool(_REST_RATE_LIMIT_403_RE.search(text))


def _is_not_found_error(error: Exception | str) -> bool:
    if isinstance(error, Exception):
        try:
            if github_review_bridge._is_not_found(error):
                return True
        except Exception:
            pass
    text = str(error or "").casefold()
    return "http 404" in text or "not found" in text


def _is_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _normalize_graphql_state(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    return text or None


def _is_untruncated_connection(conn: Any) -> tuple[list[Any] | None, str]:
    if not isinstance(conn, Mapping):
        return None, "missing GraphQL connection"
    page_info = conn.get("pageInfo")
    nodes = conn.get("nodes")
    total_count = conn.get("totalCount")
    if not isinstance(page_info, Mapping) or page_info.get("hasNextPage") is not False:
        return None, "GraphQL connection is truncated or missing pageInfo"
    if not isinstance(nodes, list):
        return None, "GraphQL connection nodes malformed"
    if isinstance(total_count, bool) or not isinstance(total_count, int) or total_count != len(nodes):
        return None, "GraphQL connection totalCount does not match nodes"
    return nodes, ""


class _BranchCiWorkflowCachingRunner:
    """Cache only the repository's Branch CI Gate workflow ID on REST lookup."""

    def __init__(
        self,
        json_runner: GitHubJsonCommandRunner,
        *,
        repository: str,
        observation_cache: PrObservationCache | None,
        use_cache: bool = True,
    ) -> None:
        self._json_runner = json_runner
        self._repository = repository
        self._observation_cache = observation_cache
        self._use_cache = use_cache
        self._workflows_endpoint = f"repos/{repository}/actions/workflows?per_page=100"
        self.used_cache = False
        self.live_workflow_id: str | None = None

    def run_json(
        self,
        args: Sequence[str],
        *,
        payload: Mapping[str, Any] | None = None,
    ) -> Any:
        cmd = [str(arg) for arg in args]
        is_workflows_list = (
            payload is None
            and cmd[:2] == ["gh", "api"]
            and len(cmd) == 3
            and cmd[2] == self._workflows_endpoint
        )
        if is_workflows_list and self._use_cache and self._observation_cache is not None:
            cached_wf_id = self._observation_cache.get_workflow_id(
                self._repository, workflow=WORKFLOW_KEY_BRANCH_CI
            )
            if cached_wf_id:
                self.used_cache = True
                return {
                    "workflows": [
                        {
                            "id": int(cached_wf_id),
                            "name": FULL_CI_WORKFLOW_NAME,
                            "state": "active",
                        }
                    ]
                }
        if payload is None:
            result = self._json_runner.run_json(cmd)
        else:
            result = self._json_runner.run_json(cmd, payload=payload)
        if is_workflows_list and isinstance(result, Mapping):
            workflows = result.get("workflows")
            if isinstance(workflows, list):
                matches = [
                    wf
                    for wf in workflows
                    if isinstance(wf, Mapping)
                    and str(wf.get("name") or "").strip()
                    in github_review_bridge.BRANCH_CI_WORKFLOW_NAMES
                    and str(wf.get("state") or "").strip().lower() == "active"
                    and str(wf.get("id") or "").strip().isdigit()
                ]
                if len(matches) == 1:
                    wf_id = str(matches[0]["id"]).strip()
                    self.live_workflow_id = wf_id
                    if self._observation_cache is not None:
                        self._observation_cache.set_workflow_id(
                            self._repository, wf_id, workflow=WORKFLOW_KEY_BRANCH_CI
                        )
                elif self._observation_cache is not None:
                    self._observation_cache.evict_workflow_id(
                        self._repository, workflow=WORKFLOW_KEY_BRANCH_CI
                    )
        return result


class _StaticWorkflowRunsJsonRunner:
    """Expose already-fetched GraphQL check-suite runs to bridge evaluation."""

    def __init__(
        self,
        *,
        repository: str,
        workflow_id: str,
        runs: Sequence[Mapping[str, Any]],
    ) -> None:
        self._repository = repository
        self._workflow_id = workflow_id
        self._runs = [dict(run) for run in runs]
        self._workflows_endpoint = f"repos/{repository}/actions/workflows?per_page=100"
        self._runs_prefix = f"repos/{repository}/actions/workflows/{workflow_id}/runs"

    def run_json(
        self,
        args: Sequence[str],
        *,
        payload: Mapping[str, Any] | None = None,
    ) -> Any:
        del payload
        cmd = [str(arg) for arg in args]
        if len(cmd) == 3 and cmd[:2] == ["gh", "api"]:
            if cmd[2] == self._workflows_endpoint:
                return {
                    "workflows": [
                        {
                            "id": int(self._workflow_id),
                            "name": FULL_CI_WORKFLOW_NAME,
                            "state": "active",
                        }
                    ]
                }
            if cmd[2].startswith(self._runs_prefix):
                return {"total_count": len(self._runs), "workflow_runs": self._runs}
        raise github_review_bridge.GitHubReviewBridgeError(
            f"unexpected static GraphQL evaluation call: {' '.join(cmd)}"
        )


def _fetch_branch_ci_runs_graphql(
    json_runner: GitHubJsonCommandRunner,
    *,
    repository: str,
    head_sha: str,
) -> tuple[str | None, list[dict[str, Any]], str]:
    """Fetch PR-bound Branch CI Gate check suites for ``head_sha`` via GraphQL.

    Returns ``(workflow_id, runs, problem)``. Fails closed on GraphQL errors,
    wrong repository/commit/workflow identity, ambiguous workflows, or any
    truncation.
    """
    if "/" not in repository:
        return None, [], "invalid repository slug"
    owner, repo = repository.split("/", 1)
    norm_head = str(head_sha or "").strip().lower()
    if not owner or not repo or not norm_head:
        return None, [], "missing repository or head SHA"
    try:
        payload = json_runner.run_json(
            [
                "gh",
                "api",
                "graphql",
                "-F",
                f"owner={owner}",
                "-F",
                f"repo={repo}",
                "-F",
                f"oid={norm_head}",
                "-f",
                f"query={_BRANCH_CI_CHECK_SUITES_GRAPHQL_QUERY}",
            ]
        )
    except subprocess.TimeoutExpired:
        raise
    except Exception as exc:
        return None, [], f"GraphQL checkSuites query failed: {exc}"
    if not isinstance(payload, Mapping):
        return None, [], "GraphQL checkSuites payload malformed"
    if payload.get("errors"):
        return None, [], "GraphQL checkSuites returned errors"
    data = payload.get("data")
    repo_obj = data.get("repository") if isinstance(data, Mapping) else None
    if not isinstance(repo_obj, Mapping):
        return None, [], "GraphQL repository missing"
    repo_name = str(repo_obj.get("nameWithOwner") or "").strip()
    if repo_name.casefold() != repository.casefold():
        return None, [], "GraphQL repository mismatch"
    commit_obj = repo_obj.get("object")
    if not isinstance(commit_obj, Mapping):
        return None, [], "GraphQL commit missing"
    if str(commit_obj.get("oid") or "").strip().lower() != norm_head:
        return None, [], "GraphQL commit oid mismatch"
    suite_nodes, suite_problem = _is_untruncated_connection(commit_obj.get("checkSuites"))
    if suite_nodes is None:
        return None, [], f"GraphQL checkSuites: {suite_problem}"

    seen_wf_ids: set[int] = set()
    runs: list[dict[str, Any]] = []
    expected_path = f".github/workflows/{FULL_CI_WORKFLOW_FILE}"
    for node in suite_nodes:
        if not isinstance(node, Mapping):
            return None, [], "GraphQL checkSuite node malformed"
        wfr = node.get("workflowRun")
        if wfr is None:
            continue
        if not isinstance(wfr, Mapping):
            return None, [], "GraphQL workflowRun malformed"
        wf = wfr.get("workflow")
        wf_file = wfr.get("file")
        if not isinstance(wf, Mapping) or not isinstance(wf_file, Mapping):
            return None, [], "GraphQL workflow identity missing"
        wf_name = str(wf.get("name") or "").strip()
        wf_path = str(wf_file.get("path") or "").strip().split("@")[0]
        name_match = wf_name in github_review_bridge.BRANCH_CI_WORKFLOW_NAMES
        path_match = wf_path == expected_path
        if not name_match and not path_match:
            continue
        if name_match != path_match:
            return None, [], "ambiguous Branch CI workflow identity in GraphQL check suite"
        if str(wf.get("state") or "").strip().upper() != "ACTIVE":
            return None, [], "Branch CI Gate workflow is not active in GraphQL"
        wf_db_id = wf.get("databaseId")
        if not _is_positive_int(wf_db_id):
            return None, [], "invalid Branch CI workflow databaseId in GraphQL"
        seen_wf_ids.add(wf_db_id)
        if len(seen_wf_ids) > 1:
            return None, [], "multiple Branch CI workflow IDs in GraphQL check suites"
        suite_repo_obj = node.get("repository")
        suite_repo = (
            str(suite_repo_obj.get("nameWithOwner") or "").strip()
            if isinstance(suite_repo_obj, Mapping)
            else ""
        )
        if suite_repo.casefold() != repository.casefold():
            return None, [], "GraphQL checkSuite repository mismatch"
        suite_id = str(node.get("id") or "").strip()
        wfr_db_id = wfr.get("databaseId")
        run_attempt = wfr.get("runAttempt")
        if not suite_id or not _is_positive_int(wfr_db_id) or not _is_positive_int(run_attempt):
            return None, [], "invalid GraphQL checkSuite or workflowRun identity"
        event = str(wfr.get("event") or "").strip()
        if not event:
            return None, [], "GraphQL workflowRun event missing"
        if event != "workflow_dispatch":
            continue
        pr_nodes, pr_problem = _is_untruncated_connection(node.get("matchingPullRequests"))
        if pr_nodes is None:
            return None, [], f"GraphQL matchingPullRequests: {pr_problem}"
        bound_prs: list[dict[str, Any]] = []
        for pr_node in pr_nodes:
            if not isinstance(pr_node, Mapping):
                return None, [], "GraphQL matchingPullRequests node malformed"
            pr_num = pr_node.get("number")
            pr_head_sha = str(pr_node.get("headRefOid") or "").strip().lower()
            pr_head_ref = str(pr_node.get("headRefName") or "").strip()
            pr_base_ref = str(pr_node.get("baseRefName") or "").strip()
            if not _is_positive_int(pr_num) or not pr_head_sha or not pr_head_ref or not pr_base_ref:
                return None, [], "GraphQL matchingPullRequests entry incomplete"
            bound_prs.append(
                {
                    "number": pr_num,
                    "head": {"sha": pr_head_sha, "ref": pr_head_ref},
                    "base": {"ref": pr_base_ref},
                }
            )
        head_repo_slug = ""
        if len(pr_nodes) == 1:
            pr_repo_obj = pr_nodes[0].get("repository")
            head_repo_obj = pr_nodes[0].get("headRepository")
            pr_repo_name = (
                str(pr_repo_obj.get("nameWithOwner") or "").strip()
                if isinstance(pr_repo_obj, Mapping)
                else ""
            )
            head_repo_name = (
                str(head_repo_obj.get("nameWithOwner") or "").strip()
                if isinstance(head_repo_obj, Mapping)
                else ""
            )
            if pr_repo_name.casefold() == repository.casefold() and head_repo_name:
                head_repo_slug = head_repo_name
        branch_obj = node.get("branch")
        branch_name = (
            str(branch_obj.get("name") or "").strip()
            if isinstance(branch_obj, Mapping)
            else ""
        )
        created_at = str(wfr.get("createdAt") or node.get("createdAt") or "").strip()
        updated_at = str(wfr.get("updatedAt") or node.get("updatedAt") or "").strip()
        runs.append(
            {
                "id": wfr_db_id,
                "workflow_id": wf_db_id,
                "run_attempt": run_attempt,
                "run_started_at": created_at,
                "created_at": created_at,
                "updated_at": updated_at,
                "path": wf_path,
                "repository": {"full_name": suite_repo},
                "head_repository": {"full_name": head_repo_slug},
                "pull_requests": bound_prs,
                "event": event,
                "head_sha": norm_head,
                "head_branch": branch_name,
                "display_title": str(wfr.get("displayTitle") or "").strip(),
                "status": _normalize_graphql_state(node.get("status")) or "",
                "conclusion": _normalize_graphql_state(node.get("conclusion")),
                "_graphql_check_suite_id": suite_id,
                "_graphql_source": True,
            }
        )
    if not seen_wf_ids:
        return None, [], "no matching active Branch CI Gate check suite found via GraphQL"
    if len(runs) > 1 and any(run.get("run_attempt", 1) > 1 for run in runs):
        created_ts = [_parse_github_timestamp(run.get("created_at")) for run in runs]
        updated_ts = [_parse_github_timestamp(run.get("updated_at")) for run in runs]
        if None in created_ts or None in updated_ts:
            return None, [], "ambiguous latest run order across rerun attempts in GraphQL"
        max_created = max(ts for ts in created_ts if ts is not None)
        max_updated = max(ts for ts in updated_ts if ts is not None)
        if created_ts.count(max_created) != 1 or updated_ts.count(max_updated) != 1:
            return None, [], "ambiguous latest run order across rerun attempts in GraphQL"
        if created_ts.index(max_created) != updated_ts.index(max_updated):
            return None, [], "ambiguous latest run order across rerun attempts in GraphQL"
    return str(next(iter(seen_wf_ids))), runs, ""


def _fetch_check_suite_jobs_graphql(
    json_runner: GitHubJsonCommandRunner,
    *,
    repository: str,
    run: Mapping[str, Any],
    pr_number: int,
    head_sha: str,
    head_branch: str,
    base: str,
    expected_conclusions: frozenset[str],
    attempt: int,
    expected_workflow_id: str | None = None,
) -> tuple[list[dict[str, Any]] | None, str]:
    """Fetch all CheckRun jobs and steps for a verified attempt-1 CheckSuite via GraphQL."""
    from urllib.parse import urlparse

    norm_head = str(head_sha or "").strip().lower()
    run_id = run.get("id")
    if not _is_positive_int(run_id) or not _is_positive_int(attempt):
        return None, "invalid run or attempt for GraphQL jobs lookup"
    if attempt != 1:
        return (
            None,
            f"GraphQL checkRuns cannot prove per-job run_attempt for rerun attempt {attempt}; waiting for REST attempt jobs",
        )
    check_suite_id = str(run.get("_graphql_check_suite_id") or "").strip()
    if not check_suite_id:
        _wf_id, gql_runs, problem = _fetch_branch_ci_runs_graphql(
            json_runner, repository=repository, head_sha=norm_head
        )
        if problem:
            return None, f"GraphQL suite lookup failed: {problem}"
        gql_latest, gql_select_reason = _select_latest_bound_full_ci_run(
            gql_runs,
            repository=repository,
            pr_number=pr_number,
            head_sha=norm_head,
            head_branch=head_branch,
            base=base,
            expected_conclusions=expected_conclusions,
            expected_workflow_id=expected_workflow_id,
        )
        if gql_latest is None:
            return None, f"GraphQL checkSuites snapshot rejected: {gql_select_reason}"
        expected_wf = str(expected_workflow_id or "").strip()
        if (
            expected_wf.isdigit()
            and str(gql_latest.get("workflow_id") or "").strip() != expected_wf
        ):
            return (
                None,
                "GraphQL checkSuites snapshot workflow_id disagrees with expected Branch CI workflow",
            )
        if sum(1 for item in gql_runs if item.get("id") == run_id) != 1:
            return None, "could not uniquely resolve GraphQL check suite for run"
        run_wf_id = run.get("workflow_id")
        if (
            gql_latest.get("id") != run_id
            or gql_latest.get("run_attempt") != attempt
            or str(gql_latest.get("head_sha") or "").strip().lower() != norm_head
            or _normalize_graphql_state(gql_latest.get("status"))
            != _normalize_graphql_state(run.get("status"))
            or _normalize_graphql_state(gql_latest.get("conclusion"))
            != _normalize_graphql_state(run.get("conclusion"))
            or (_is_positive_int(run_wf_id) and gql_latest.get("workflow_id") != run_wf_id)
        ):
            return (
                None,
                "GraphQL checkSuites snapshot disagrees with selected REST run",
            )
        check_suite_id = str(gql_latest.get("_graphql_check_suite_id") or "").strip()
        if not check_suite_id:
            return None, "GraphQL check suite ID missing"
    try:
        payload = json_runner.run_json(
            [
                "gh",
                "api",
                "graphql",
                "-F",
                f"id={check_suite_id}",
                "-f",
                f"query={_BRANCH_CI_CHECK_SUITE_JOBS_GRAPHQL_QUERY}",
            ]
        )
    except subprocess.TimeoutExpired:
        raise
    except Exception as exc:
        return None, f"GraphQL checkSuite jobs query failed: {exc}"
    if not isinstance(payload, Mapping):
        return None, "GraphQL checkSuite jobs payload malformed"
    if payload.get("errors"):
        return None, "GraphQL checkSuite jobs returned errors"
    data = payload.get("data")
    node = data.get("node") if isinstance(data, Mapping) else None
    if not isinstance(node, Mapping):
        return None, "GraphQL checkSuite node missing"
    if str(node.get("id") or "").strip() != check_suite_id:
        return None, "GraphQL checkSuite node id mismatch"
    commit_obj = node.get("commit")
    if not isinstance(commit_obj, Mapping) or str(commit_obj.get("oid") or "").strip().lower() != norm_head:
        return None, "GraphQL checkSuite commit mismatch"
    wfr = node.get("workflowRun")
    if (
        not isinstance(wfr, Mapping)
        or wfr.get("databaseId") != run_id
        or wfr.get("runAttempt") != 1
        or wfr.get("runAttempt") != attempt
    ):
        return None, "GraphQL checkSuite run or attempt mismatch"
    if _normalize_graphql_state(node.get("status")) != "completed":
        return None, "GraphQL checkSuite is not completed"
    if _normalize_graphql_state(node.get("conclusion")) != _normalize_graphql_state(run.get("conclusion")):
        return None, "GraphQL checkSuite conclusion mismatch"
    cr_nodes, cr_problem = _is_untruncated_connection(node.get("checkRuns"))
    if cr_nodes is None:
        return None, f"GraphQL checkRuns: {cr_problem}"

    jobs: list[dict[str, Any]] = []
    for cr in cr_nodes:
        if not isinstance(cr, Mapping):
            return None, "GraphQL checkRun node malformed"
        cr_id = cr.get("databaseId")
        cr_name = str(cr.get("name") or "").strip()
        if not _is_positive_int(cr_id) or not cr_name:
            return None, "GraphQL checkRun missing id or name"
        details_url = str(cr.get("detailsUrl") or "").strip()
        if not details_url:
            return None, "GraphQL checkRun missing detailsUrl"
        parsed_url = urlparse(details_url)
        expected_suffix = f"/actions/runs/{run_id}/job/{cr_id}"
        expected_path = f"/{repository.casefold()}{expected_suffix}"
        url_path = parsed_url.path.rstrip("/").casefold()
        if parsed_url.scheme:
            if url_path != expected_path:
                return None, "GraphQL job detailsUrl does not match repository, run, or job"
        elif not url_path.endswith(expected_suffix):
            return None, "GraphQL job detailsUrl does not match run or job"
        step_nodes, step_problem = _is_untruncated_connection(cr.get("steps"))
        if step_nodes is None:
            return None, f"GraphQL checkRun steps: {step_problem}"
        steps: list[dict[str, Any]] = []
        for step in step_nodes:
            if not isinstance(step, Mapping) or not str(step.get("name") or "").strip():
                return None, "GraphQL checkRun step malformed"
            steps.append(
                {
                    "name": str(step["name"]),
                    "status": _normalize_graphql_state(step.get("status")) or "",
                    "conclusion": _normalize_graphql_state(step.get("conclusion")),
                }
            )
        jobs.append(
            {
                "id": cr_id,
                "name": cr_name,
                "status": _normalize_graphql_state(cr.get("status")) or "",
                "conclusion": _normalize_graphql_state(cr.get("conclusion")),
                "head_sha": norm_head,
                "run_id": run_id,
                "run_attempt": attempt,
                "steps": steps,
            }
        )
    return jobs, ""


def inspect_full_ci_dispatch_state(
    json_runner: GitHubJsonCommandRunner,
    *,
    repository: str,
    binding: github_review_bridge.ReviewBinding,
    now: float | None = None,
    observation_cache: PrObservationCache | None = None,
    bypass_workflow_cache: bool = False,
) -> github_review_bridge.FullCiDispatchState:
    """Return tri-state dispatch status for ``(binding.pr, binding.head_sha)``.

    Caches the repository's Branch CI Gate ``workflow_id`` separately from the
    canonical review gate inside ``PrObservationCache``. When a cached ID hits
    HTTP 404, returns runs from another workflow, or yields ``not_dispatched``,
    it revalidates live before allowing any caller to dispatch CI. Under REST
    HTTP 403/rate-limit exhaustion, falls back to fail-closed GraphQL
    ``checkSuites`` inspection without ever returning ``not_dispatched``.
    """

    def _run_bridge_check(
        *, use_cache: bool
    ) -> tuple[github_review_bridge.FullCiDispatchState, _BranchCiWorkflowCachingRunner]:
        caching_runner = _BranchCiWorkflowCachingRunner(
            json_runner,
            repository=repository,
            observation_cache=observation_cache,
            use_cache=use_cache,
        )
        checked = github_review_bridge.inspect_branch_ci_dispatch_state(
            caching_runner,
            repository=repository,
            binding=binding,
            now=now,
            recent_min_interval_seconds=FULL_CI_REDISPATCH_MIN_INTERVAL_SECONDS,
        )
        return checked, caching_runner

    state, caching_runner = _run_bridge_check(
        use_cache=observation_cache is not None and not bypass_workflow_cache
    )
    authoritative_live_workflow_id: str | None = (
        None if caching_runner.used_cache else caching_runner.live_workflow_id
    )
    expected_path = f".github/workflows/{FULL_CI_WORKFLOW_FILE}"
    if caching_runner.used_cache:
        wrong_workflow_run = bool(
            state.fetched_runs
            and any(
                isinstance(run, Mapping)
                and str(run.get("path") or "").strip()
                and str(run.get("path") or "").strip().split("@")[0] != expected_path
                for run in state.fetched_runs
            )
        )
        cached_not_found = (
            state.status == github_review_bridge.FULL_CI_STATUS_UNKNOWN
            and _is_not_found_error(state.detail)
        )
        needs_live_recheck = (
            wrong_workflow_run
            or cached_not_found
            or state.status == github_review_bridge.FULL_CI_STATUS_NOT_DISPATCHED
        )
        if needs_live_recheck:
            if (wrong_workflow_run or cached_not_found) and observation_cache is not None:
                observation_cache.evict_workflow_id(
                    repository, workflow=WORKFLOW_KEY_BRANCH_CI
                )
            live_state, live_runner = _run_bridge_check(use_cache=False)
            authoritative_live_workflow_id = live_runner.live_workflow_id
            if (
                live_state.status == github_review_bridge.FULL_CI_STATUS_UNSUPPORTED
                and observation_cache is not None
            ):
                observation_cache.evict_workflow_id(
                    repository, workflow=WORKFLOW_KEY_BRANCH_CI
                )
            if (
                live_runner.live_workflow_id is not None
                and state.workflow_id
                and live_runner.live_workflow_id != state.workflow_id
                and observation_cache is not None
            ):
                observation_cache.set_workflow_id(
                    repository,
                    live_runner.live_workflow_id,
                    workflow=WORKFLOW_KEY_BRANCH_CI,
                )
            state = live_state

    if (
        state.status == github_review_bridge.FULL_CI_STATUS_UNKNOWN
        and _is_rest_rate_limit_or_403(state.detail)
    ):
        gql_wf_id, gql_runs, gql_problem = _fetch_branch_ci_runs_graphql(
            json_runner, repository=repository, head_sha=binding.head_sha
        )
        if gql_problem or not gql_wf_id:
            return github_review_bridge.FullCiDispatchState(
                status=github_review_bridge.FULL_CI_STATUS_UNKNOWN,
                detail=f"{state.detail}; GraphQL fallback unavailable: {gql_problem}",
            )
        if (
            authoritative_live_workflow_id is not None
            and gql_wf_id != authoritative_live_workflow_id
        ):
            return github_review_bridge.FullCiDispatchState(
                status=github_review_bridge.FULL_CI_STATUS_UNKNOWN,
                detail=(
                    f"{state.detail}; GraphQL fallback rejected: live REST "
                    f"Branch CI Gate workflow_id {authoritative_live_workflow_id} "
                    f"conflicts with GraphQL workflow_id {gql_wf_id}"
                ),
                workflow_id=authoritative_live_workflow_id,
            )
        if observation_cache is not None:
            observation_cache.set_workflow_id(
                repository, gql_wf_id, workflow=WORKFLOW_KEY_BRANCH_CI
            )
        gql_runner = _StaticWorkflowRunsJsonRunner(
            repository=repository,
            workflow_id=gql_wf_id,
            runs=gql_runs,
        )
        gql_state = github_review_bridge.inspect_branch_ci_dispatch_state(
            gql_runner,
            repository=repository,
            binding=binding,
            now=now,
            recent_min_interval_seconds=FULL_CI_REDISPATCH_MIN_INTERVAL_SECONDS,
        )
        if gql_state.status == github_review_bridge.FULL_CI_STATUS_NOT_DISPATCHED:
            if (
                gql_state.run_status == "completed"
                and gql_state.run_conclusion
                in github_review_bridge.FULL_CI_DISPATCH_TERMINAL_RETRYABLE_CONCLUSIONS
                and gql_state.fetched_runs
            ):
                return github_review_bridge.FullCiDispatchState(
                    status=github_review_bridge.FULL_CI_STATUS_UNKNOWN,
                    detail=(
                        f"{gql_state.detail} (GraphQL fallback under REST 403; "
                        "refusing re-dispatch)"
                    ),
                    workflow_id=gql_state.workflow_id,
                    run_id=gql_state.run_id,
                    run_status=gql_state.run_status,
                    run_conclusion=gql_state.run_conclusion,
                    fetched_runs=gql_state.fetched_runs,
                )
            return github_review_bridge.FullCiDispatchState(
                status=github_review_bridge.FULL_CI_STATUS_UNKNOWN,
                detail=(
                    f"{state.detail}; GraphQL fallback found no verified Branch CI Gate "
                    f"run for PR #{binding.pr} ({binding.head_sha[:12]})"
                ),
                workflow_id=gql_state.workflow_id,
            )
        return gql_state

    return state


def outstanding_full_ci_dispatch_wait(
    json_runner: GitHubJsonCommandRunner,
    *,
    repository: str,
    head_sha: str,
    pr_number: int = 0,
    head_branch: str = "",
    base: str = "dev",
    now: float | None = None,
    observation_cache: PrObservationCache | None = None,
) -> str | None:
    """Describe why full Branch CI should NOT be re-dispatched (dispatched or unknown)."""

    binding = github_review_bridge.ReviewBinding(
        pr=int(pr_number),
        head_sha=head_sha,
        head_branch=head_branch,
        base=base,
    )
    state = inspect_full_ci_dispatch_state(
        json_runner,
        repository=repository,
        binding=binding,
        now=now,
        observation_cache=observation_cache,
    )
    if state.status == github_review_bridge.FULL_CI_STATUS_DISPATCHED:
        return state.detail
    if state.status == github_review_bridge.FULL_CI_STATUS_UNKNOWN:
        return f"full CI dispatch state unknown ({state.detail})"
    return None


def missing_required_only(
    rollup: Any, checks: CheckSummary, required_contexts: Sequence[str]
) -> tuple[str, ...]:
    """Required contexts absent from the rollup, if they alone keep it pending."""

    if checks.state != "pending" or not isinstance(rollup, list):
        return ()
    # Also reads entries that a newer same-name run superseded.
    if incomplete_rollup_checks(rollup):
        return ()
    present = {check_name(item) for item in rollup if isinstance(item, Mapping)}
    missing = tuple(
        context
        for context in required_contexts
        if context not in present
        and context != github_review_bridge.CANONICAL_REVIEW_CONTEXT
    )
    return missing if set(checks.pending) <= set(missing) else ()


def _job_step_succeeded(job: Mapping[str, Any], name: str) -> bool:
    return [
        (step["status"], step["conclusion"])
        for step in job["steps"]
        if step["name"] == name
    ] == [("completed", "success")]


def _is_unrelated_full_ci_run(
    run: Mapping[str, Any], *, pr_number: int, head_branch: str
) -> bool:
    """True only when a same-SHA run plainly belongs to something else.

    A push run, or a dispatch naming another PR on another branch, says nothing
    about this PR. Anything less explicit stays and keeps the gate waiting.
    """

    event = run.get("event")
    if event and event != "workflow_dispatch":
        return True
    named = re.search(r"\bPR#(\d+)\b", str(run.get("display_title") or ""))
    branch = run.get("head_branch")
    return bool(
        named and int(named.group(1)) != pr_number and branch and branch != head_branch
    )


class _SnapshotJsonRunner:
    """Answer each read once, so one verdict never mixes two observations."""

    def __init__(self, json_runner: GitHubJsonCommandRunner) -> None:
        self._json_runner = json_runner
        self._reads: dict[tuple[str, ...], tuple[Any, Exception | None]] = {}

    def run_json(self, args: Sequence[str]) -> Any:
        key = tuple(args)
        if key not in self._reads:
            try:
                self._reads[key] = (self._json_runner.run_json(args), None)
            except Exception as exc:
                self._reads[key] = (None, exc)
        value, error = self._reads[key]
        if error is not None:
            raise error
        return value


def _select_latest_bound_full_ci_run(
    runs: Sequence[Mapping[str, Any]],
    *,
    repository: str,
    pr_number: int,
    head_sha: str,
    head_branch: str,
    base: str,
    expected_conclusions: frozenset[str],
    expected_workflow_id: str | None = None,
) -> tuple[Mapping[str, Any] | None, str]:
    """Select the single latest PR-bound Branch CI run without fetching jobs."""

    runs = [
        run
        for run in runs
        if not _is_unrelated_full_ci_run(
            run, pr_number=pr_number, head_branch=head_branch
        )
    ]
    if not runs:
        return None, "no run for this head"
    if any(run["status"] != "completed" for run in runs):
        return None, "a run for this head is not completed"
    started = [_parse_github_timestamp(run["run_started_at"]) for run in runs]
    if None in started or started.count(max(started)) != 1:
        return None, "the latest run cannot be determined"
    run = runs[started.index(max(started))]
    expected_wf = str(expected_workflow_id or "").strip()
    if (
        expected_wf.isdigit()
        and run.get("workflow_id") is not None
        and str(run.get("workflow_id")).strip() != expected_wf
    ):
        return (
            None,
            "the latest run workflow_id disagrees with expected active Branch CI workflow",
        )
    slug = repository.casefold()
    bound_prs = run["pull_requests"]
    if not (
        run["event"] == "workflow_dispatch"
        and run["path"].split("@")[0]
        == f".github/workflows/{FULL_CI_WORKFLOW_FILE}"
        and run["repository"]["full_name"].casefold() == slug
        and run["head_repository"]["full_name"].casefold() == slug
        and run["head_sha"] == head_sha
        and run["head_branch"] == head_branch
        and run["display_title"]
        == f"{FULL_CI_WORKFLOW_NAME} PR#{pr_number} {head_sha}"
        and len(bound_prs) == 1
        and bound_prs[0]["number"] == pr_number
        and bound_prs[0]["head"]["sha"] == head_sha
        and bound_prs[0]["head"]["ref"] == head_branch
        and bound_prs[0]["base"]["ref"] == base
    ):
        return None, "the latest run is not uniquely bound to this PR head"
    if run["conclusion"] not in expected_conclusions:
        return None, f"the latest run concluded {run['conclusion']}"
    attempt = run["run_attempt"]
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt <= 0:
        return None, "invalid run attempt"
    return run, ""


def _select_latest_bound_full_ci_run_and_jobs(
    json_runner: GitHubJsonCommandRunner,
    *,
    runs: Sequence[Mapping[str, Any]],
    repository: str,
    pr_number: int,
    head_sha: str,
    head_branch: str,
    base: str,
    expected_conclusions: frozenset[str],
    require_pin: bool = True,
    expected_workflow_id: str | None = None,
) -> tuple[Mapping[str, Any] | None, tuple[Mapping[str, Any], ...], dict[str, Mapping[str, Any]], str]:
    """Select the single latest PR-bound Branch CI run and verify its jobs."""

    run, select_reason = _select_latest_bound_full_ci_run(
        runs,
        repository=repository,
        pr_number=pr_number,
        head_sha=head_sha,
        head_branch=head_branch,
        base=base,
        expected_conclusions=expected_conclusions,
        expected_workflow_id=expected_workflow_id,
    )
    if run is None:
        return None, (), {}, select_reason
    attempt = run["run_attempt"]
    if run.get("_graphql_source"):
        jobs, jobs_problem = _fetch_check_suite_jobs_graphql(
            json_runner,
            repository=repository,
            run=run,
            pr_number=pr_number,
            head_sha=head_sha,
            head_branch=head_branch,
            base=base,
            expected_conclusions=expected_conclusions,
            attempt=attempt,
            expected_workflow_id=expected_workflow_id,
        )
        if jobs is None:
            return None, (), {}, jobs_problem
    else:
        try:
            payload = json_runner.run_json(
                [
                    "gh",
                    "api",
                    f"repos/{repository}/actions/runs/{run['id']}/attempts/{attempt}"
                    "/jobs?per_page=100",
                ]
            )
        except subprocess.TimeoutExpired:
            raise
        except Exception as exc:
            if not _is_rest_rate_limit_or_403(exc):
                raise
            jobs, jobs_problem = _fetch_check_suite_jobs_graphql(
                json_runner,
                repository=repository,
                run=run,
                pr_number=pr_number,
                head_sha=head_sha,
                head_branch=head_branch,
                base=base,
                expected_conclusions=expected_conclusions,
                attempt=attempt,
                expected_workflow_id=expected_workflow_id,
            )
            if jobs is None:
                return None, (), {}, jobs_problem
        else:
            jobs = payload["jobs"]
            if payload["total_count"] != len(jobs):
                return None, (), {}, "job list is truncated"
    if any(
        (job["run_id"], job["run_attempt"], job["head_sha"])
        != (run["id"], attempt, head_sha)
        for job in jobs
    ):
        return None, (), {}, "a job belongs to another run, attempt or head"
    if any(job["status"] != "completed" for job in jobs):
        return None, (), {}, "a job of the latest run is not completed"
    by_name = {job["name"]: job for job in jobs}
    if len(by_name) != len(jobs):
        return None, (), {}, "job names are not unique"
    if len({job["id"] for job in jobs}) != len(jobs):
        return None, (), {}, "job ids are not unique"
    pin = by_name.get(FULL_CI_MERGE_PIN_JOB)
    # Without this proof the run never established which tree it tested.
    if require_pin and not (
        pin
        and pin["conclusion"] == "success"
        and _job_step_succeeded(pin, FULL_CI_MERGE_PIN_STEP)
    ):
        return None, (), {}, "the merge tree under test is not proven"
    return run, tuple(jobs), by_name, ""


def _evaluate_confirmed_full_ci_failure(
    json_runner: GitHubJsonCommandRunner,
    *,
    runs: Sequence[Mapping[str, Any]],
    repository: str,
    pr_number: int,
    head_sha: str,
    head_branch: str,
    base: str,
    required_contexts: Sequence[str],
    expected_workflow_id: str | None = None,
) -> tuple[str | None, str]:
    """Prove failure from a complete set of Branch CI workflow runs for ``head_sha``."""

    run, jobs, _by_name, reason = _select_latest_bound_full_ci_run_and_jobs(
        json_runner,
        runs=runs,
        repository=repository,
        pr_number=pr_number,
        head_sha=head_sha,
        head_branch=head_branch,
        base=base,
        expected_conclusions=FULL_CI_FAILED_CONCLUSIONS,
        expected_workflow_id=expected_workflow_id,
    )
    if run is None:
        return None, reason
    attempt = run["run_attempt"]
    failed = [
        job for job in jobs if job["conclusion"] in FULL_CI_FAILED_CONCLUSIONS
    ]
    required = [job for job in failed if job["name"] in required_contexts]
    if not required:
        return None, "no required job failed"
    proven = [
        job
        for job in required
        if any(
            _job_step_succeeded(item, FULL_CI_MERGE_TREE_STEP)
            for item in (
                [leg for leg in failed if leg["name"] in FULL_CI_AGGREGATE_LEGS]
                if job["name"] == FULL_CI_AGGREGATE_JOB
                else [job]
            )
        )
    ]
    if not proven:
        unproven = ", ".join(job["name"] for job in required)
        return None, f"{unproven} failed without a proven merge tree"
    named = ", ".join(f"{job['name']} (job {job['id']})" for job in proven)
    others = ", ".join(job["name"] for job in failed if job not in proven)
    return (
        f"full CI run {run['id']}/{attempt} failed required {named}"
        + (f"; other failed jobs: {others}" if others else "")
    ), ""


def _evaluate_confirmed_full_ci_success(
    json_runner: GitHubJsonCommandRunner,
    *,
    runs: Sequence[Mapping[str, Any]],
    repository: str,
    pr_number: int,
    head_sha: str,
    head_branch: str,
    base: str,
    required_contexts: Sequence[str],
    missing_required: Sequence[str] = (),
    expected_workflow_id: str | None = None,
) -> tuple[str | None, str]:
    """Prove success of required full CI jobs from the latest bound PR dispatch.

    A run that failed only in the status publication job still proves its tests.
    """

    run, jobs, by_name, reason = _select_latest_bound_full_ci_run_and_jobs(
        json_runner,
        runs=runs,
        repository=repository,
        pr_number=pr_number,
        head_sha=head_sha,
        head_branch=head_branch,
        base=base,
        expected_conclusions=FULL_CI_FAILED_CONCLUSIONS | {"success"},
        expected_workflow_id=expected_workflow_id,
    )
    if run is None:
        return None, reason
    if run["conclusion"] != "success" and [
        job["name"] for job in jobs if job["conclusion"] not in {"success", "skipped"}
    ] != [FULL_CI_PUBLISH_JOB]:
        return None, f"the latest run concluded {run['conclusion']}"
    required_full = tuple(
        ctx for ctx in required_contexts if ctx in FULL_CI_REQUIRED_CONTEXTS
    )
    target_contexts = tuple(dict.fromkeys((*required_full, *missing_required)))
    if not target_contexts:
        return None, "no required full CI contexts to verify"
    for ctx in target_contexts:
        job = by_name.get(ctx)
        if job is None:
            return None, f"required {ctx} is missing from latest run"
        if job["conclusion"] != "success":
            return None, f"required {ctx} concluded {job['conclusion']}"
    for ctx in required_contexts:
        if ctx in target_contexts:
            continue
        other_job = by_name.get(ctx)
        if other_job is not None and other_job["conclusion"] != "success":
            return None, f"required {ctx} concluded {other_job['conclusion']}"
    present_legs = [
        by_name[name] for name in FULL_CI_AGGREGATE_LEGS if name in by_name
    ]
    for leg in present_legs:
        if leg["conclusion"] not in {"success", "skipped"}:
            return None, f"aggregate leg {leg['name']} concluded {leg['conclusion']}"
    for ctx in target_contexts:
        job = by_name[ctx]
        if ctx == FULL_CI_AGGREGATE_JOB:
            if not _job_step_succeeded(job, FULL_CI_AGGREGATE_STEP):
                return None, "Service suites aggregate check step is not proven"
            if any(
                step.get("name") == FULL_CI_PERSONA_CONTRACT_STEP
                for step in job["steps"]
            ):
                if not _job_step_succeeded(job, FULL_CI_PERSONA_CONTRACT_STEP):
                    return None, "Service suites persona owner contract step is not proven"
            succeeded_legs = [
                leg for leg in present_legs if leg["conclusion"] == "success"
            ]
            skipped_legs = [
                leg for leg in present_legs if leg["conclusion"] == "skipped"
            ]
            for leg in succeeded_legs:
                if not _job_step_succeeded(leg, FULL_CI_MERGE_TREE_STEP):
                    return None, f"{leg['name']} succeeded without a proven merge tree"
            core_skipped = [
                leg
                for leg in skipped_legs
                if leg["name"] != FULL_CI_PERSONA_CONTRACT_LEG
            ]
            docs_job = by_name.get(FULL_CI_DOCS_CLASSIFIER_JOB)
            docs_proven = bool(
                docs_job
                and docs_job["conclusion"] == "success"
                and _job_step_succeeded(docs_job, FULL_CI_MERGE_TREE_STEP)
            )
            if core_skipped and not docs_proven:
                return (
                    None,
                    "Service suites skipped core legs without a proven docs-only classification",
                )
            if not succeeded_legs and not (core_skipped and docs_proven):
                return None, "Service suites succeeded without a proven merge tree"
        else:
            if not _job_step_succeeded(job, FULL_CI_MERGE_TREE_STEP):
                return None, f"{ctx} succeeded without a proven merge tree"
    return (
        f"full CI run {run['id']}/{run['run_attempt']} verified required "
        f"{', '.join(target_contexts)}",
        "",
    )


def confirmed_full_ci_success(
    json_runner: GitHubJsonCommandRunner,
    *,
    repository: str,
    pr_number: int,
    head_sha: str,
    head_branch: str,
    base: str,
    required_contexts: Sequence[str],
    missing_required: Sequence[str] = (),
    runs: Sequence[Mapping[str, Any]] | None = None,
    expected_workflow_id: str | None = None,
) -> tuple[str | None, str]:
    """Prove that required full CI jobs succeeded on the latest bound PR dispatch."""

    try:
        if runs is None:
            payload = json_runner.run_json(
                [
                    "gh",
                    "api",
                    f"repos/{repository}/actions/workflows/{FULL_CI_WORKFLOW_FILE}/runs"
                    f"?head_sha={head_sha}&per_page=100",
                ]
            )
            fetched = payload["workflow_runs"]
            if payload["total_count"] != len(fetched):
                return None, "run list is truncated"
            runs = fetched
        return _evaluate_confirmed_full_ci_success(
            json_runner,
            runs=runs,
            repository=repository,
            pr_number=pr_number,
            head_sha=head_sha,
            head_branch=head_branch,
            base=base,
            required_contexts=required_contexts,
            missing_required=missing_required,
            expected_workflow_id=expected_workflow_id,
        )
    except (
        github_review_bridge.GitHubReviewBridgeError,
        subprocess.TimeoutExpired,
        KeyError,
        TypeError,
        AttributeError,
    ) as exc:
        return None, f"state is unknown ({type(exc).__name__})"


def _full_ci_workflow_drift(
    json_runner: GitHubJsonCommandRunner,
    *,
    repository: str,
    head_sha: str,
    base: str,
) -> tuple[str, ...]:
    """Workflows the Pin job will keep refusing for this head until it is refreshed.

    The merged blob differs from the head blob exactly when the base changed the
    file since the merge base and the head does not already carry that content.
    """

    compare = json_runner.run_json(
        ["gh", "api", f"repos/{repository}/compare/{base}...{head_sha}"]
    )
    base_tip = compare["base_commit"]["sha"]
    merge_base = compare["merge_base_commit"]["sha"]
    changed = [
        str(item[key])
        for item in compare["files"]
        for key in ("filename", "previous_filename")
        if item.get(key)
    ]
    scripts_dir = str(Path(__file__).resolve().parents[1])
    if scripts_dir not in sys.path:
        sys.path.append(scripts_dir)
    import ci_fast_checks  # deferred: needs PyYAML and only this path uses it

    paths = [ci_fast_checks.DEFAULT_DISPATCH_WORKFLOW_PATH]
    if ci_fast_checks.match_persona_owner_contract_paths(changed):
        paths.append(ci_fast_checks.PERSONA_OWNER_CONTRACT_WORKFLOW_PATH)

    def blob(path: str, ref: str) -> str:
        return json_runner.run_json(
            ["gh", "api", f"repos/{repository}/contents/{path}?ref={ref}"]
        )["sha"]

    return tuple(
        path
        for path in paths
        if blob(path, base_tip) not in {blob(path, head_sha), blob(path, merge_base)}
    )


@dataclass(frozen=True)
class FailedFullCiVerdict:
    """What a completed failed full CI run proves about its PR head."""

    kind: Literal[
        "test_failure", "workflow_drift", "publish_failed", "unproven", "unknown"
    ]
    detail: str
    publish_job_id: int = 0
    run_attempt: int = 0


def classify_failed_full_ci_run(
    json_runner: GitHubJsonCommandRunner,
    *,
    runs: Sequence[Mapping[str, Any]],
    repository: str,
    pr_number: int,
    head_sha: str,
    head_branch: str,
    base: str,
    required_contexts: Sequence[str],
    missing_required: Sequence[str] = (),
    expected_workflow_id: str | None = None,
) -> FailedFullCiVerdict:
    """Single reading of a failed run, shared by integration and the merge lock."""

    json_runner = _SnapshotJsonRunner(json_runner)
    bound = {
        "repository": repository,
        "pr_number": pr_number,
        "head_sha": head_sha,
        "head_branch": head_branch,
        "base": base,
    }
    failure, failure_reason = confirmed_full_ci_failure(
        json_runner,
        runs=runs,
        required_contexts=required_contexts,
        expected_workflow_id=expected_workflow_id,
        **bound,
    )
    if failure:
        return FailedFullCiVerdict("test_failure", failure)
    try:
        run, jobs, by_name, reason = _select_latest_bound_full_ci_run_and_jobs(
            json_runner,
            runs=runs,
            expected_conclusions=(
                github_review_bridge.FULL_CI_DISPATCH_TERMINAL_RETRYABLE_CONCLUSIONS
            ),
            require_pin=False,
            expected_workflow_id=expected_workflow_id,
            **bound,
        )
        if run is None:
            return FailedFullCiVerdict("unknown", reason)
        publish = by_name.get(FULL_CI_PUBLISH_JOB)
        if publish and publish["conclusion"] in FULL_CI_FAILED_CONCLUSIONS:
            success, _reason = confirmed_full_ci_success(
                json_runner,
                runs=runs,
                required_contexts=required_contexts,
                missing_required=missing_required,
                expected_workflow_id=expected_workflow_id,
                **bound,
            )
            if success:
                return FailedFullCiVerdict(
                    "publish_failed",
                    f"full CI run {run['id']}/{run['run_attempt']} passed its tests "
                    "but failed to publish their statuses",
                    publish_job_id=publish["id"],
                    run_attempt=run["run_attempt"],
                )
        pin = by_name.get(FULL_CI_MERGE_PIN_JOB)
        if pin and pin["conclusion"] == "failure":
            drifted = _full_ci_workflow_drift(
                json_runner, repository=repository, head_sha=head_sha, base=base
            )
            if drifted:
                return FailedFullCiVerdict(
                    "workflow_drift",
                    f"full CI run {run['id']}/{run['run_attempt']} could not pin its "
                    f"merge tree: {', '.join(drifted)} drifted from {base}; refresh the "
                    "branch, push a new head and re-handoff for review",
                )
        return FailedFullCiVerdict("unproven", failure_reason)
    except (
        github_review_bridge.GitHubReviewBridgeError,
        subprocess.TimeoutExpired,
        CommandFailure,
        ImportError,
        KeyError,
        TypeError,
        AttributeError,
    ) as exc:
        return FailedFullCiVerdict("unknown", f"state is unknown ({type(exc).__name__})")


def unproven_full_ci_attempts(
    runs: Sequence[Mapping[str, Any]],
    *,
    pr_number: int,
    head_sha: str,
    head_branch: str,
) -> int:
    """Attempts already spent on unsuccessful dispatches of this PR head."""

    return sum(
        run.get("run_attempt") or 1
        for run in runs
        if run.get("conclusion") != "success"
        and github_review_bridge._workflow_run_matches_pr_head(
            run, pr_number=pr_number, head_sha=head_sha, head_branch=head_branch
        )
    )


def published_full_ci_failures(rollup: Any) -> frozenset[str]:
    """Full CI contexts that are red only through a dispatched run's commit status.

    Branch CI Gate writes these statuses when an attempt ends, so while a rerun
    is queued or running the rollup still shows the previous attempt's result.
    A failing check run, or a status naming no run, is not one of them.
    """

    published: set[str] = set()
    genuine: set[str] = set()
    for item in latest_check_runs(rollup) if isinstance(rollup, list) else ():
        if not isinstance(item, Mapping):
            continue
        values = {
            normalize_state(item.get(key)) for key in ("conclusion", "state", "status")
        }
        if not values & FAILURE_VALUES:
            continue
        name = check_name(item)
        if (
            name in FULL_CI_REQUIRED_CONTEXTS
            and item.get("context")
            and _CHECK_RUN_ID_RE.search(str(item.get("targetUrl") or ""))
        ):
            published.add(name)
        else:
            genuine.add(name)
    return frozenset(published - genuine)


def judge_published_full_ci_failure(
    json_runner: GitHubJsonCommandRunner,
    *,
    repository: str,
    binding: github_review_bridge.ReviewBinding,
    required_contexts: Sequence[str],
    published: frozenset[str],
    observation_cache: PrObservationCache | None = None,
    bypass_workflow_cache: bool = False,
) -> FailedFullCiVerdict:
    """Ask the latest attempt for this PR head whether a published red still holds."""

    state = inspect_full_ci_dispatch_state(
        json_runner,
        repository=repository,
        binding=binding,
        observation_cache=observation_cache,
        bypass_workflow_cache=bypass_workflow_cache,
    )
    if state.fetched_runs is None:
        return FailedFullCiVerdict("unknown", state.detail)
    return classify_failed_full_ci_run(
        json_runner,
        runs=state.fetched_runs,
        repository=repository,
        pr_number=binding.pr,
        head_sha=binding.head_sha,
        head_branch=binding.head_branch,
        base=binding.base,
        required_contexts=required_contexts,
        missing_required=tuple(sorted(published)),
        expected_workflow_id=state.workflow_id,
    )


def confirmed_full_ci_failure(
    json_runner: GitHubJsonCommandRunner,
    *,
    repository: str,
    pr_number: int,
    head_sha: str,
    head_branch: str,
    base: str,
    required_contexts: Sequence[str],
    runs: Sequence[Mapping[str, Any]] | None = None,
    expected_workflow_id: str | None = None,
) -> tuple[str | None, str]:
    """Prove that the dispatched full CI of this exact PR head failed.

    A ``workflow_dispatch`` run never joins the PR status rollup, so its failed
    required jobs stay "unreported" there. Returns ``(failure, "")`` only for a
    proven failure and ``(None, reason)`` otherwise. It never reports success:
    a context absent from the rollup stays unmet. Each required job of the run
    is judged on its own, including ones the rollup reports green from the
    pre-review checks. When ``runs`` is supplied (e.g. from
    :func:`inspect_full_ci_dispatch_state`), no extra runs query is issued.
    """

    try:
        if runs is None:
            payload = json_runner.run_json(
                [
                    "gh",
                    "api",
                    f"repos/{repository}/actions/workflows/{FULL_CI_WORKFLOW_FILE}/runs"
                    f"?head_sha={head_sha}&per_page=100",
                ]
            )
            fetched = payload["workflow_runs"]
            if payload["total_count"] != len(fetched):
                return None, "run list is truncated"
            runs = fetched
        return _evaluate_confirmed_full_ci_failure(
            json_runner,
            runs=runs,
            repository=repository,
            pr_number=pr_number,
            head_sha=head_sha,
            head_branch=head_branch,
            base=base,
            required_contexts=required_contexts,
            expected_workflow_id=expected_workflow_id,
        )
    except (
        github_review_bridge.GitHubReviewBridgeError,
        subprocess.TimeoutExpired,
        KeyError,
        TypeError,
        AttributeError,
    ) as exc:
        return None, f"state is unknown ({type(exc).__name__})"


def _parse_github_timestamp(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        from datetime import datetime, timezone

        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def outstanding_gate_dispatch_wait(
    json_runner: GitHubJsonCommandRunner,
    *,
    repository: str,
    head_sha: str,
    now: float | None = None,
    observation_cache: PrObservationCache | None = None,
) -> str | None:
    """Describe an in-flight/recent dispatched gate run for ``head_sha``.

    The workflow's concurrency group is keyed on the head sha with
    cancel-in-progress, so dispatching again while an earlier dispatched run is
    still queued cancels it and sends it to the back of the runner queue.
    Returns a human wait description, or None when a dispatch is warranted.
    Lookup failures fail open (None): a duplicate dispatch is the old behavior.
    """

    current = time.time() if now is None else now
    try:
        workflow_id = (
            observation_cache.get_workflow_id(repository)
            if observation_cache is not None
            else None
        )
        if not workflow_id:
            workflow_id = github_review_bridge._canonical_review_gate_workflow_id(
                json_runner, repository=repository
            )
            if observation_cache is not None:
                observation_cache.set_workflow_id(repository, workflow_id)
        payload = json_runner.run_json(
            [
                "gh",
                "api",
                f"repos/{repository}/actions/workflows/{workflow_id}/runs"
                "?event=workflow_dispatch&per_page=100",
            ]
        )
    except Exception:
        return None
    runs = payload.get("workflow_runs") if isinstance(payload, Mapping) else None
    if not isinstance(runs, list):
        return None
    for run in runs:
        if not isinstance(run, Mapping):
            continue
        # canonical-review-gate.yml run-name carries the dispatched head sha.
        if head_sha not in str(run.get("display_title") or run.get("name") or ""):
            continue
        created = _parse_github_timestamp(run.get("created_at"))
        if created is None:
            continue
        age = max(0.0, current - created)
        status = str(run.get("status") or "").lower()
        if status in GATE_REDISPATCH_ACTIVE_STATUSES:
            if age < GATE_REDISPATCH_ACTIVE_MAX_AGE_SECONDS:
                return (
                    f"dispatched gate run {run.get('id')} is {status} "
                    f"({int(age // 60)}m old)"
                )
        elif age < GATE_REDISPATCH_MIN_INTERVAL_SECONDS:
            return (
                f"gate run {run.get('id')} was dispatched {int(age // 60)}m ago "
                f"({status or 'unknown'})"
            )
    return None


def make_integrator_tag_lookup(
    json_runner: GitHubJsonCommandRunner,
) -> canonical_review_gate_ci.TagLookup:
    def _lookup(repository: str, ref_or_sha: str) -> Any:
        prefix = "refs/tags/"
        if ref_or_sha.startswith(prefix):
            tag_name = ref_or_sha[len(prefix):]
            encoded = quote(tag_name, safe="")
            endpoint = f"repos/{repository}/git/refs/tags/{encoded}"
        else:
            endpoint = f"repos/{repository}/git/tags/{ref_or_sha}"
        try:
            data = json_runner.run_json(["gh", "api", endpoint])
        except Exception as exc:
            if github_review_bridge._is_not_found(exc):
                return None
            raise
        if data is None:
            return canonical_review_gate_ci.MalformedPayload(None)
        return data

    return _lookup


def _exact_head_independent_reviewer_approval(
    candidate: TaskCandidate,
    gate: ReviewGate,
    decision: review_gate.GateDecision,
    *,
    pr_number: int,
) -> tuple[str, str] | None:
    """Return ``(reviewer, message)`` iff the task store holds a
    ``review_approved`` for the exact PR head by an assigned reviewer distinct
    from the owner.
    """

    del gate  # ``decision`` already evaluated ``gate`` against the live PR.
    if (
        decision.policy != review_gate.POLICY_REVIEW_BEFORE_MERGE
        or not decision.allow_merge
        or decision.reason != "exact_head_approved"
    ):
        return None
    contract = decision.contract
    if not isinstance(contract, Mapping):
        return None
    if str(contract.get("source") or "").strip().lower() != "active":
        return None
    if str(contract.get("status") or "").strip().lower() != "review_approved":
        return None
    if not contract.get("requires_independent_review"):
        return None
    owner = str(contract.get("owner") or "").strip()
    reviewer = str(contract.get("reviewer") or "").strip()
    if not owner or not reviewer:
        return None
    normalized_owner = review_gate.normalize_agent(owner)
    normalized_reviewer = review_gate.normalize_agent(reviewer)
    if (
        not normalized_owner
        or not normalized_reviewer
        or normalized_reviewer == normalized_owner
        or normalized_reviewer == review_gate.normalize_agent("Human/Ops")
    ):
        return None
    if candidate.owner and review_gate.normalize_agent(candidate.owner) != normalized_owner:
        return None
    if (
        candidate.reviewer
        and review_gate.normalize_agent(candidate.reviewer) != normalized_reviewer
    ):
        return None
    approval = decision.approval
    if (
        not isinstance(approval, Mapping)
        or approval.get("revoked_at")
        or approval.get("revocation_type")
        or approval.get("scan_error")
        or approval.get("binding_error")
        or not approval.get("binding_present")
    ):
        return None
    if str(approval.get("authority") or "") != review_gate.APPROVAL_KIND_REVIEWER:
        return None
    if review_gate.normalize_agent(approval.get("reviewer")) != normalized_reviewer:
        return None
    if (
        str(approval.get("approved_head_sha") or "").strip().lower()
        != decision.head_oid.lower()
    ):
        return None
    if approval.get("approved_pr_number") != pr_number:
        return None
    message = (
        str(approval.get("message") or "").strip()
        or f"Exact-head review approved for {candidate.task_id}."
    )
    return reviewer, message


def ignored_diagnostic_note(checks: CheckSummary) -> str:
    """Render auditable context for statuses excluded from merge blocking."""

    if not checks.ignored_diagnostic:
        return ""
    return (
        " Ignored explicitly non-required diagnostics: "
        f"{', '.join(checks.ignored_diagnostic)}."
    )


def pr_number(pr: Mapping[str, Any]) -> int | None:
    try:
        return int(pr.get("number"))
    except (TypeError, ValueError):
        return None


def gh_json(runner: CommandRunner, args: Sequence[str], *, cwd: Path = ROOT) -> Any:
    result = runner.run(["gh", *args], cwd=cwd)
    text = result.stdout.strip()
    if not text:
        return None
    return json.loads(text)


def _fetch_rollup_graphql_details(
    runner: CommandRunner,
    url: str,
    number: int,
    *,
    root: Path = ROOT,
) -> tuple[dict[tuple[str, str], bool], dict[str, str]]:
    """Fetch ``isRequired`` and CheckRun ``workflowRun.event`` via GraphQL.

    Returns ``(is_required_map, run_id_to_event_map)``. Fails closed (empty
    mappings) if the GraphQL request fails.
    """
    repository = github_review_bridge.repository_from_pull_request_url(url)
    if not repository or "/" not in repository:
        return {}, {}
    owner, repo = repository.split("/", 1)
    query = """
query($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      statusCheckRollup {
        contexts(first: 100) {
          nodes {
            __typename
            ... on CheckRun {
              name
              detailsUrl
              isRequired(pullRequestNumber: $number)
              checkSuite {
                workflowRun {
                  event
                  databaseId
                }
              }
            }
            ... on StatusContext {
              context
              isRequired(pullRequestNumber: $number)
            }
          }
        }
      }
    }
  }
}
"""
    try:
        payload = gh_json(
            runner,
            [
                "api",
                "graphql",
                "-F",
                f"owner={owner}",
                "-F",
                f"repo={repo}",
                "-F",
                f"number={number}",
                "-f",
                f"query={query}",
            ],
            cwd=root,
        )
        if not isinstance(payload, Mapping):
            return {}, {}
        data = payload.get("data")
        if not isinstance(data, Mapping):
            return {}, {}
        repo_obj = data.get("repository")
        if not isinstance(repo_obj, Mapping):
            return {}, {}
        pr_obj = repo_obj.get("pullRequest")
        if not isinstance(pr_obj, Mapping):
            return {}, {}
        rollup_obj = pr_obj.get("statusCheckRollup")
        if not isinstance(rollup_obj, Mapping):
            return {}, {}
        contexts_obj = rollup_obj.get("contexts")
        if not isinstance(contexts_obj, Mapping):
            return {}, {}
        nodes = contexts_obj.get("nodes")
        if not isinstance(nodes, list):
            return {}, {}

        result: dict[tuple[str, str], bool] = {}
        events_by_run_id: dict[str, str] = {}
        for node in nodes:
            if not isinstance(node, Mapping):
                continue
            typename = str(node.get("__typename") or "").strip()
            name_key = str(node.get("name") or node.get("context") or "").strip()
            is_req = node.get("isRequired")
            if typename and name_key and isinstance(is_req, bool):
                key = (typename, name_key)
                result[key] = result.get(key, False) or is_req
            if typename == "CheckRun":
                run_id = _check_run_workflow_run_id(node)
                ev = _check_run_event(node)
                if run_id and ev:
                    events_by_run_id[run_id] = ev
        return result, events_by_run_id
    except subprocess.TimeoutExpired:
        # A final authority-window timeout must abort the merge, never be
        # downgraded to "requiredness unavailable".
        raise
    except Exception:
        return {}, {}


def fetch_is_required_map(
    runner: CommandRunner,
    url: str,
    number: int,
    *,
    root: Path = ROOT,
) -> dict[tuple[str, str], bool]:
    """Fetch isRequired for PR status checks via GraphQL.

    Returns a mapping of (typename, name_or_context) -> is_required boolean.
    Fails closed (returns empty dict) if GraphQL request fails.
    """
    is_req_map, _events = _fetch_rollup_graphql_details(runner, url, number, root=root)
    return is_req_map


def _is_ignorable_diagnostic_candidate(item: Mapping[str, Any]) -> bool:
    """Return True if a non-succeeding check matches a known diagnostic issuer."""
    values = {
        normalize_state(item.get("conclusion")),
        normalize_state(item.get("state")),
        normalize_state(item.get("status")),
    } - {""}
    if values and (values & SUCCESS_VALUES) and not (values & (FAILURE_VALUES | PENDING_VALUES)):
        return False
    workflow_name = str(item.get("workflowName") or "").strip()
    if workflow_name in IGNORABLE_DIAGNOSTIC_WORKFLOWS:
        return True
    name = check_name(item)
    if (
        name == CANONICAL_REVIEW_PUBLISHER_CHECK
        and workflow_name in CANONICAL_REVIEW_PUBLISHER_WORKFLOWS
    ):
        return True
    typename = item.get("__typename")
    explicit_name = str(item.get("name") or "").strip()
    if (
        typename == "CheckRun"
        and explicit_name == BRANCH_CI_DOCS_CLASSIFIER_CHECK
        and workflow_name in BRANCH_CI_DOCS_CLASSIFIER_WORKFLOWS
    ):
        return True
    return False


def _rollup_needs_is_required_enrichment(rollup: Sequence[Any]) -> list[tuple[str, str]]:
    """Return ``(typename, name)`` keys of non-succeeding diagnostic candidates missing isRequired."""
    needed: list[tuple[str, str]] = []
    for item in rollup:
        if not isinstance(item, Mapping):
            continue
        if "isRequired" in item or "is_required" in item:
            continue
        if _is_ignorable_diagnostic_candidate(item):
            typename = str(item.get("__typename") or "").strip()
            needed.append((typename, check_name(item)))
    return needed


def _rollup_needs_event_enrichment(rollup: Sequence[Any]) -> bool:
    """True if a check has >=2 distinct workflow runs, missing event, and a non-success."""
    groups: dict[tuple[str, str, str], list[Mapping[str, Any]]] = {}
    for item in rollup:
        if not isinstance(item, Mapping):
            continue
        typename = str(item.get("__typename") or "").strip()
        if typename not in {"", "CheckRun"}:
            continue
        run_id = _check_run_workflow_run_id(item)
        if not run_id:
            continue
        key = (typename, str(item.get("workflowName") or "").strip(), check_name(item))
        groups.setdefault(key, []).append(item)
    for items in groups.values():
        run_ids = {_check_run_workflow_run_id(it) for it in items}
        if len(run_ids) < 2:
            continue
        if not any(not _check_run_event(it) for it in items):
            continue
        for it in items:
            values = {
                normalize_state(it.get("conclusion")),
                normalize_state(it.get("state")),
                normalize_state(it.get("status")),
            } - {""}
            if values & (FAILURE_VALUES | PENDING_VALUES):
                return True
    return False


def enrich_pr_status_rollup(
    pr: Mapping[str, Any] | None,
    runner: CommandRunner,
    *,
    root: Path = ROOT,
    require_diagnostic_candidate: bool = False,
    observation_cache: PrObservationCache | None = None,
    bypass_cache: bool = False,
) -> Mapping[str, Any] | None:
    if not isinstance(pr, Mapping):
        return pr
    rollup = pr.get("statusCheckRollup")
    if not isinstance(rollup, list) or not rollup:
        return pr

    all_present = all(
        isinstance(item, Mapping) and ("isRequired" in item or "is_required" in item)
        for item in rollup
    )
    needs_events = _rollup_needs_event_enrichment(rollup)
    if all_present and not needs_events:
        return pr

    candidate_keys = _rollup_needs_is_required_enrichment(rollup)
    if require_diagnostic_candidate and not candidate_keys and not needs_events:
        return pr

    number = pr_number(pr)
    url = str(pr.get("url") or "")
    if not number or not url:
        return pr

    repo_slug = github_review_bridge.repository_from_pull_request_url(url) or ""
    head_sha = str(pr.get("headRefOid") or "").strip().lower()
    is_req_map: dict[tuple[str, str], bool] | None = None
    events_by_run_id: dict[str, str] = {}
    if not bypass_cache and not needs_events and observation_cache is not None and repo_slug and head_sha:
        lookup_keys = candidate_keys or [
            (str(item.get("__typename") or "").strip(), check_name(item))
            for item in rollup
            if isinstance(item, Mapping)
            and "isRequired" not in item
            and "is_required" not in item
        ]
        is_req_map = observation_cache.get_is_required_map(
            repo_slug, number, head_sha, lookup_keys
        )
    if is_req_map is None or needs_events:
        fetched_req_map, events_by_run_id = _fetch_rollup_graphql_details(
            runner, url, number, root=root
        )
        if is_req_map is None:
            is_req_map = fetched_req_map
        if not bypass_cache and observation_cache is not None and repo_slug and head_sha and is_req_map:
            observation_cache.set_is_required_map(repo_slug, number, head_sha, is_req_map)
    if not is_req_map and not events_by_run_id:
        return pr

    new_rollup: list[dict[str, Any]] = []
    for item in rollup:
        if not isinstance(item, Mapping):
            new_rollup.append(item)
            continue
        item_dict = dict(item)
        if is_req_map and "isRequired" not in item_dict and "is_required" not in item_dict:
            typename = str(item_dict.get("__typename") or "").strip()
            name_key = check_name(item_dict)
            key = (typename, name_key)
            if key in is_req_map:
                item_dict["isRequired"] = is_req_map[key]
        if events_by_run_id and not _check_run_event(item_dict):
            run_id = _check_run_workflow_run_id(item_dict)
            if run_id in events_by_run_id:
                item_dict["event"] = events_by_run_id[run_id]
        new_rollup.append(item_dict)

    return {**pr, "statusCheckRollup": new_rollup}


def is_versioned_task_branch(base_branch: str, head_ref: str) -> bool:
    """True when head_ref is `<base_branch>-v<N>`, a rewritten replacement branch."""

    return re.fullmatch(re.escape(base_branch) + r"-v[0-9]+", head_ref or "") is not None


def fetch_pr_for_task(
    candidate: TaskCandidate,
    settings: Settings,
    runner: CommandRunner,
    *,
    root: Path = ROOT,
    state: str = "open",
    bypass_cache: bool = False,
    observation_cache: PrObservationCache | None = None,
) -> Mapping[str, Any] | None:
    if not bypass_cache and state == "open" and observation_cache is not None:
        cached = observation_cache.get_waiting_entry(candidate)
        if cached is not None and _probe_cached_pr_unchanged(
            candidate, cached, runner, root=root
        ):
            observation_cache.mark_last_hit(candidate)
            return dict(cached["pr"])

    head_branch = resolve_authoritative_head_branch(candidate)
    # Always fetch only ``number`` from ``gh pr list`` (1 GraphQL point,
    # nodeCount=10) and full details via ``gh pr view`` (1 GraphQL point,
    # nodeCount=10201 with paginated statusCheckRollup via preloadPrChecks),
    # rather than ``gh pr list --json PR_DETAIL_FIELDS --limit 10`` which costs
    # 10 GraphQL points (nodeCount=102020) and truncates rollup at 100 contexts.
    listing = gh_json(
        runner,
        [
            "pr",
            "list",
            "--head",
            head_branch,
            "--base",
            candidate.target_branch,
            "--state",
            state,
            "--json",
            "number",
            "--limit",
            "10",
        ],
        cwd=root,
    )
    if (not isinstance(listing, list) or not listing) and head_branch != candidate.branch:
        listing = gh_json(
            runner,
            [
                "pr",
                "list",
                "--head",
                candidate.branch,
                "--base",
                candidate.target_branch,
                "--state",
                state,
                "--json",
                "number",
                "--limit",
                "10",
            ],
            cwd=root,
        )
    if not isinstance(listing, list) or not listing:
        return None
    if state == "open" and len(listing) > 1:
        # GitHub ambiguity is never resolved by picking the first row: a second
        # open PR for the same task branch can carry a different head than the
        # one the reviewer approved.
        raise AmbiguousPullRequests(candidate.branch, [item.get("number") for item in listing])
    first = listing[0]
    if not isinstance(first, Mapping):
        return None
    number = first.get("number")
    if number is None:
        return None
    details = gh_json(
        runner,
        [
            "pr",
            "view",
            str(number),
            "--json",
            PR_DETAIL_FIELDS,
        ],
        cwd=root,
    )
    if not isinstance(details, Mapping):
        return None
    if state == "open" and bypass_cache:
        missing = missing_pr_safety_fields(details)
        if missing:
            raise AutoIntegratorError(
                f"PR #{details.get('number', first.get('number'))} metadata is incomplete; "
                f"missing required safety fields: {', '.join(missing)}"
            )
    enriched = enrich_pr_status_rollup(
        details,
        runner,
        root=root,
        require_diagnostic_candidate=not bypass_cache,
        observation_cache=observation_cache,
        bypass_cache=bypass_cache,
    )
    if state == "open" and observation_cache is not None and isinstance(enriched, Mapping):
        observation_cache.record_live_observation(candidate, enriched)
    return enriched


def validate_pr(candidate: TaskCandidate, pr: Mapping[str, Any], settings: Settings) -> str | None:
    if bool(pr.get("isDraft")):
        return "pr-is-draft"
    head_ref = str(pr.get("headRefName") or "")
    if head_ref != candidate.branch and not is_versioned_task_branch(candidate.branch, head_ref):
        return "head-branch-mismatch"
    if str(pr.get("baseRefName") or "") != candidate.target_branch:
        return "base-branch-mismatch"
    pr_repo = github_review_bridge.repository_from_pull_request_url(pr.get("url"))
    if pr_repo and candidate.repository_slug:
        if pr_repo.strip().casefold() != candidate.repository_slug.strip().casefold():
            return "repository-mismatch"
    return None


def pr_merge_commit_oid(pr: Mapping[str, Any]) -> str:
    merge_commit = pr.get("mergeCommit")
    if not isinstance(merge_commit, Mapping):
        return ""
    return str(merge_commit.get("oid") or "").strip()


def target_contains_commit(
    oid: str,
    target_branch: str,
    runner: CommandRunner,
    *,
    root: Path = ROOT,
) -> bool:
    runner.run(["git", "fetch", "origin", target_branch, "--quiet"], cwd=root)
    result = runner.run(
        ["git", "merge-base", "--is-ancestor", oid, f"origin/{target_branch}"],
        cwd=root,
        check=False,
    )
    return result.returncode == 0


def _directory_is_writable(path: Path) -> bool:
    """Prove a directory can create and remove a file, not merely mode-check it."""

    fd: int | None = None
    probe_path: str | None = None
    try:
        fd, probe_path = tempfile.mkstemp(prefix=".pantheon-integrator-write-", dir=path)
        return True
    except OSError:
        return False
    finally:
        if fd is not None:
            os.close(fd)
        if probe_path is not None:
            try:
                os.unlink(probe_path)
            except FileNotFoundError:
                pass


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _read_lock_metadata(handle: Any) -> dict[str, Any]:
    handle.seek(0)
    raw = handle.read().strip()
    if not raw:
        return {}
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return {"state": "invalid", "raw": raw[:200]}
    return dict(payload) if isinstance(payload, Mapping) else {"state": "invalid"}


def _write_lock_metadata(handle: Any, payload: Mapping[str, Any]) -> None:
    handle.seek(0)
    handle.truncate()
    json.dump(dict(payload), handle, sort_keys=True)
    handle.write("\n")
    handle.flush()
    os.fsync(handle.fileno())


def _lock_owner_detail(metadata: Mapping[str, Any]) -> str:
    try:
        pid = int(metadata.get("pid") or 0)
    except (TypeError, ValueError):
        pid = 0
    if pid > 0:
        state = "alive" if _pid_is_alive(pid) else "not alive"
        return f"pid={pid} ({state}), owner={metadata.get('owner_id') or 'legacy'}"
    return "owner metadata unavailable"


def _lock_path_matches_handle(lock_path: Path, handle: Any) -> bool:
    """Return whether ``lock_path`` still names the inode held by ``handle``.

    The pre-flock integrator used an ``O_EXCL`` sentinel which it unlinked on
    exit.  During a rolling migration a new runner can open that legacy inode
    immediately before the legacy owner unlinks it.  A flock on the now
    unlinked inode does not exclude another runner which recreates the path, so
    every successful acquisition must prove that the pathname and descriptor
    still identify the same inode before it can become merge owner.
    """

    try:
        opened = os.fstat(handle.fileno())
        current = os.stat(lock_path)
    except OSError:
        return False
    return (opened.st_dev, opened.st_ino) == (current.st_dev, current.st_ino)


def _release_lock_handle(handle: Any) -> None:
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


def _new_lock_owner_metadata() -> dict[str, Any]:
    return {
        "schema": LOCK_SCHEMA,
        "state": "held",
        "owner": "supervisor_integration_runner",
        "owner_id": f"{os.uname().nodename}:{os.getpid()}:{time.time_ns()}",
        "pid": os.getpid(),
        "created_at": int(time.time()),
    }


def _publish_new_lock(
    lock_path: Path,
) -> tuple[Any, dict[str, Any]] | None:
    """Publish a fully initialized, already-flocked inode without replacement.

    A creator must never expose the empty inode produced by ``O_CREAT``.  The
    private inode is locked and durably initialized first, then a hard link is
    used as the no-replace publication primitive.  Losing the link race simply
    means reopening the winning stable pathname on the next loop iteration.
    """

    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{lock_path.name}.publish-", dir=lock_path.parent
    )
    temporary_path = Path(temporary_name)
    handle = os.fdopen(fd, "r+", encoding="utf-8")
    published = False
    try:
        os.chmod(temporary_path, 0o600)
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        metadata = _new_lock_owner_metadata()
        _write_lock_metadata(handle, metadata)
        try:
            os.link(temporary_path, lock_path)
        except FileExistsError:
            return None
        published = True
        if not _lock_path_matches_handle(lock_path, handle):
            raise IntegrationLockError(
                f"published auto-integrator lock inode changed: {lock_path}"
            )
        try:
            parent_fd = os.open(lock_path.parent, os.O_RDONLY)
            try:
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
        except OSError:
            # Metadata is already fsynced and the link operation is atomic.
            # Some filesystems do not permit fsync on directories.
            pass
        return handle, metadata
    except OSError as exc:
        raise IntegrationLockError(
            f"cannot publish auto-integrator lock {lock_path}: {exc}"
        ) from exc
    finally:
        try:
            temporary_path.unlink()
        except FileNotFoundError:
            pass
        if not published or not _lock_path_matches_handle(lock_path, handle):
            if not handle.closed:
                _release_lock_handle(handle)


_HELD_INTEGRATION_LOCKS: dict[str, os.stat_result] = {}


def _register_held_lock(lock_path: Path, stat: os.stat_result) -> None:
    _HELD_INTEGRATION_LOCKS[str(lock_path)] = stat
    try:
        _HELD_INTEGRATION_LOCKS[str(lock_path.expanduser().resolve())] = stat
    except OSError:
        pass


def _unregister_held_lock(lock_path: Path) -> None:
    _HELD_INTEGRATION_LOCKS.pop(str(lock_path), None)
    try:
        _HELD_INTEGRATION_LOCKS.pop(str(lock_path.expanduser().resolve()), None)
    except OSError:
        pass


def _get_held_lock_stat(lock_path: Path) -> os.stat_result | None:
    stat = _HELD_INTEGRATION_LOCKS.get(str(lock_path))
    if stat is not None:
        return stat
    try:
        return _HELD_INTEGRATION_LOCKS.get(str(lock_path.expanduser().resolve()))
    except OSError:
        return None


@contextmanager
def lock_file(lock_path: Path, *, enabled: bool = True) -> Iterator[None]:
    """Hold the integration lock with kernel lifetime and durable owner metadata.

    ``flock`` releases automatically if the runner disappears. The on-disk
    metadata makes contention diagnosable and lets a later runner record that
    it recovered a legacy/dead-owner sentinel without ever stealing a live
    kernel lock.
    """

    if not enabled:
        yield
        return
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise IntegrationLockError(
            f"cannot create auto-integrator lock parent {lock_path.parent}: {exc}"
        ) from exc
    if not lock_path.parent.is_dir() or not _directory_is_writable(lock_path.parent):
        raise IntegrationLockError(
            f"auto-integrator lock parent is not writable: {lock_path.parent}"
        )
    handle: Any | None = None
    owner_metadata: dict[str, Any] = {}
    while handle is None:
        created = _publish_new_lock(lock_path)
        if created is not None:
            handle, owner_metadata = created
            break
        try:
            flags = os.O_RDWR
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            fd = os.open(str(lock_path), flags)
        except OSError as exc:
            raise IntegrationLockError(
                f"cannot open auto-integrator lock {lock_path}: {exc}"
            ) from exc

        candidate_handle = os.fdopen(fd, "r+", encoding="utf-8")
        try:
            try:
                fcntl.flock(
                    candidate_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB
                )
            except OSError as exc:
                if exc.errno not in {errno.EACCES, errno.EAGAIN}:
                    raise IntegrationLockError(
                        f"cannot acquire auto-integrator lock {lock_path}: {exc}"
                    ) from exc
                raise IntegrationLockHeld(
                    f"auto-integrator lock is already held: {lock_path} "
                    "(owner metadata is protected by the active flock)"
                ) from exc

            if not _lock_path_matches_handle(lock_path, candidate_handle):
                # A legacy owner unlinked the sentinel after this descriptor was
                # opened. Never become merge owner on an unreachable inode.
                _release_lock_handle(candidate_handle)
                continue

            previous = _read_lock_metadata(candidate_handle)
            if not previous:
                raise IntegrationLockError(
                    f"auto-integrator lock metadata is empty: {lock_path}"
                )
            try:
                previous_pid = int(previous.get("pid") or 0)
            except (TypeError, ValueError):
                previous_pid = 0
            previous_state = str(previous.get("state") or "held").strip().lower()
            if previous and previous_state == "invalid":
                raise IntegrationLockError(
                    f"auto-integrator lock metadata is corrupt: {lock_path}"
                )
            if (
                previous
                and previous_state != "released"
                and _pid_is_alive(previous_pid)
            ):
                # Compatibility with the legacy O_EXCL sentinel: an old runner
                # can still be active without holding flock. Refuse to steal it.
                raise IntegrationLockHeld(
                    f"auto-integrator legacy lock has a live owner: {lock_path} "
                    f"({_lock_owner_detail(previous)})"
                )
            if previous and previous_state != "released" and previous_pid <= 0:
                raise IntegrationLockError(
                    f"auto-integrator lock metadata has no recoverable owner PID: {lock_path}"
                )

            # A legacy owner removes its sentinel before exiting. Recheck after
            # the PID observation so that its unlink cannot strand our flock on
            # the old inode while another runner locks a recreated path.
            if not _lock_path_matches_handle(lock_path, candidate_handle):
                _release_lock_handle(candidate_handle)
                continue

            owner_metadata = _new_lock_owner_metadata()
            if previous and previous_state != "released":
                owner_metadata["recovered_from"] = previous
            try:
                _write_lock_metadata(candidate_handle, owner_metadata)
            except OSError as exc:
                raise IntegrationLockError(
                    f"cannot write auto-integrator lock metadata {lock_path}: {exc}"
                ) from exc
            if not _lock_path_matches_handle(lock_path, candidate_handle):
                _release_lock_handle(candidate_handle)
                owner_metadata = {}
                continue
            handle = candidate_handle
        except Exception:
            if not candidate_handle.closed:
                _release_lock_handle(candidate_handle)
            raise

    held_stat = os.fstat(handle.fileno())
    _register_held_lock(lock_path, held_stat)
    try:
        yield
    finally:
        _unregister_held_lock(lock_path)
        if owner_metadata:
            released = {
                **owner_metadata,
                "state": "released",
                "released_at": int(time.time()),
            }
            try:
                _write_lock_metadata(handle, released)
            except OSError:
                # Kernel unlock still happens; a later runner can recover the
                # stale held metadata after this process exits.
                pass
        _release_lock_handle(handle)


def resolve_authoritative_head_branch(
    candidate: TaskCandidate,
    *,
    head_branch: str = "",
) -> str:
    cleaned_head = str(head_branch or "").strip()
    if cleaned_head:
        return cleaned_head
    raw_review = candidate.raw_task.get("review_binding")
    if isinstance(raw_review, Mapping):
        bound_head = str(raw_review.get("head_branch") or "").strip()
        if bound_head:
            return bound_head
    raw_delivery = candidate.raw_task.get("delivery_binding")
    if isinstance(raw_delivery, Mapping):
        bound_head = str(raw_delivery.get("head_branch") or "").strip()
        if bound_head:
            return bound_head
    return str(candidate.branch or "").strip()


def fetch_refs(
    candidate: TaskCandidate,
    runner: CommandRunner,
    *,
    root: Path,
    head_branch: str = "",
    exact_head: str = "",
) -> None:
    runner.run(["git", "fetch", "origin", candidate.target_branch, "--quiet"], cwd=root)
    authoritative_branch = resolve_authoritative_head_branch(
        candidate, head_branch=head_branch
    )
    if authoritative_branch:
        runner.run(
            [
                "git",
                "fetch",
                "origin",
                f"+refs/heads/{authoritative_branch}:refs/remotes/origin/{authoritative_branch}",
                "--quiet",
            ],
            cwd=root,
        )

    optional_branches: set[str] = set()
    candidate_branch = str(candidate.branch or "").strip()
    if candidate_branch and candidate_branch != authoritative_branch:
        optional_branches.add(candidate_branch)
    raw_delivery = candidate.raw_task.get("delivery_binding")
    if isinstance(raw_delivery, Mapping):
        bound_head = str(raw_delivery.get("head_branch") or "").strip()
        if bound_head and bound_head != authoritative_branch:
            optional_branches.add(bound_head)
    raw_review = candidate.raw_task.get("review_binding")
    if isinstance(raw_review, Mapping):
        bound_head = str(raw_review.get("head_branch") or "").strip()
        if bound_head and bound_head != authoritative_branch:
            optional_branches.add(bound_head)

    for branch in sorted(optional_branches):
        runner.run(
            [
                "git",
                "fetch",
                "origin",
                f"+refs/heads/{branch}:refs/remotes/origin/{branch}",
                "--quiet",
            ],
            cwd=root,
            check=False,
        )
    if exact_head and review_gate.OID_RE.fullmatch(exact_head):
        runner.run(
            ["git", "fetch", "origin", exact_head, "--quiet"],
            cwd=root,
            check=False,
        )


def run_rebase_smoke(
    candidate: TaskCandidate,
    settings: Settings,
    runner: CommandRunner,
    *,
    root: Path,
    execute: bool,
    extra_smoke_commands: Sequence[str] = (),
    allow_push: bool = True,
    exact_head: str = "",
    head_branch: str = "",
) -> tuple[bool, str]:
    fetch_refs(
        candidate,
        runner,
        root=root,
        head_branch=head_branch,
        exact_head=exact_head,
    )
    commands = tuple(extra_smoke_commands) or settings.smoke_commands

    if not allow_push:
        # Review-before-merge PRs are approved by exact head.  Pantheon task
        # branches are composed by merging the current dev base into the task
        # branch, so running `git rebase origin/dev` here would linearize a
        # merge-rich, already-current graph and can report a false conflict.
        # For gated delivery the only safe question is whether the reviewed
        # head already contains the target base.  If it does, smoke that
        # immutable head directly; if it does not, require the owner to refresh
        # and get a new exact-head review.
        if not exact_head:
            return False, "exact_head_missing"
        ancestry = runner.run(
            [
                "git",
                "merge-base",
                "--is-ancestor",
                f"origin/{candidate.target_branch}",
                exact_head,
            ],
            cwd=root,
            check=False,
        )
        if ancestry.returncode == 0:
            with tempfile.TemporaryDirectory(prefix=f"pantheon-integrate-{candidate.task_id}-") as tmp:
                worktree = Path(tmp)
                runner.run(["git", "worktree", "add", "--detach", str(worktree), exact_head], cwd=root)
                try:
                    for command in commands:
                        runner.run_shell(command, cwd=worktree)
                    return False, "clean_exact_head"
                finally:
                    runner.run(["git", "worktree", "remove", "--force", str(worktree)], cwd=root, check=False)

        # The exact head is behind dev. Exercise the combined tree only to
        # distinguish a true conflict from ordinary staleness. The result is
        # never pushed or queued; the owner must refresh the task branch before
        # a later pass can issue a synchronous exact-head merge.
        with tempfile.TemporaryDirectory(prefix=f"pantheon-integrate-{candidate.task_id}-") as tmp:
            worktree = Path(tmp)
            runner.run(["git", "worktree", "add", "--detach", str(worktree), exact_head], cwd=root)
            try:
                merge = runner.run(
                    [
                        "git",
                        *DISPOSABLE_MERGE_IDENTITY,
                        "merge",
                        "--no-edit",
                        f"origin/{candidate.target_branch}",
                    ],
                    cwd=worktree,
                    check=False,
                )
                if merge.returncode != 0:
                    runner.run(["git", "merge", "--abort"], cwd=worktree, check=False)
                    return False, "exact_head_merge_conflict"
                for command in commands:
                    runner.run_shell(command, cwd=worktree)
                return False, "exact_head_verified_clean"
            finally:
                runner.run(["git", "worktree", "remove", "--force", str(worktree)], cwd=root, check=False)

    target_branch = (
        resolve_authoritative_head_branch(candidate, head_branch=head_branch)
        or candidate.branch
    )
    with tempfile.TemporaryDirectory(prefix=f"pantheon-integrate-{candidate.task_id}-") as tmp:
        worktree = Path(tmp)
        runner.run(["git", "worktree", "add", "--detach", str(worktree), f"origin/{target_branch}"], cwd=root)
        try:
            before = runner.run(["git", "rev-parse", "HEAD"], cwd=worktree).stdout.strip()
            rebase = runner.run(["git", "rebase", f"origin/{candidate.target_branch}"], cwd=worktree, check=False)
            if rebase.returncode != 0:
                runner.run(["git", "rebase", "--abort"], cwd=worktree, check=False)
                return False, "rebase_conflict"
            for command in commands:
                runner.run_shell(command, cwd=worktree)
            after = runner.run(["git", "rev-parse", "HEAD"], cwd=worktree).stdout.strip()
            changed = after != before
            pushed = False
            if execute and allow_push and changed:
                runner.run(
                    ["git", "push", "--force-with-lease", "origin", f"HEAD:{target_branch}"],
                    cwd=worktree,
                )
                pushed = True
            if pushed:
                return True, "rebased_and_pushed"
            # `rebase_required` means the branch would have to move to land.
            # Under review-before-merge that invalidates the reviewed head, so
            # the caller must not push it.
            return False, "rebase_required" if changed else "clean_rebase"
        finally:
            runner.run(["git", "worktree", "remove", "--force", str(worktree)], cwd=root, check=False)


def merge_command(
    candidate: TaskCandidate,
    number: int,
    *,
    exact_head: str,
) -> list[str]:
    slug = normalize_github_repo_slug(candidate.repository_slug)
    if len(slug.split("/")) != 2 or any(
        not part or part in {".", ".."} for part in slug.split("/")
    ):
        raise ValueError("direct task merge requires a canonical owner/repository slug")
    exact_head = str(exact_head or "").strip().lower()
    if not review_gate.OID_RE.fullmatch(exact_head):
        raise ValueError("direct task merge requires an exact 40-hex head commit")
    # The REST endpoint is synchronous and the `sha` field is an optimistic
    # concurrency guard. Unlike `gh pr merge`, it cannot silently hand merge
    # authority to auto-merge or a repository merge queue.
    return [
        "gh",
        "api",
        "--method",
        "PUT",
        f"repos/{slug}/pulls/{number}/merge",
        "-f",
        f"sha={exact_head}",
        "-f",
        f"merge_method={DEFAULT_MERGE_METHOD}",
    ]


def disable_auto_merge(
    number: int | None,
    runner: CommandRunner,
    *,
    root: Path,
    execute: bool,
) -> bool:
    """Revoke a premature auto-merge request on a gated PR."""

    if number is None or not execute:
        return False
    result = runner.run(["gh", "pr", "merge", str(number), "--disable-auto"], cwd=root, check=False)
    return result.returncode == 0


def read_auto_merge_request(
    number: int | None,
    runner: CommandRunner,
    *,
    root: Path,
) -> Any:
    """Read the live auto-merge grant after a revocation attempt.

    `gh pr merge --disable-auto` returning zero is not an authority signal by
    itself: the request can remain armed if GitHub/gh reports success while the
    server-side state was unchanged. The integrator must therefore re-read the
    PR before it emits any direct merge command.
    """

    if number is None:
        raise AutoIntegratorError("cannot verify autoMergeRequest without a PR number")
    try:
        payload = gh_json(
            runner,
            [
                "pr",
                "view",
                str(number),
                "--json",
                "autoMergeRequest",
            ],
            cwd=root,
        )
    except (CommandFailure, AutoIntegratorError, json.JSONDecodeError) as exc:
        raise AutoIntegratorError(f"cannot verify autoMergeRequest after revocation: {exc}") from exc
    if not isinstance(payload, Mapping) or "autoMergeRequest" not in payload:
        raise AutoIntegratorError("cannot verify autoMergeRequest after revocation: malformed gh response")
    return payload.get("autoMergeRequest")


def has_auto_merge_request(pr: Mapping[str, Any]) -> bool:
    return pr.get("autoMergeRequest") is not None


def _decision_status_is_eligible(decision: review_gate.GateDecision) -> bool:
    status = str(decision.contract.get("status") or "").strip().lower()
    if decision.policy == review_gate.POLICY_MERGE_THEN_REVIEW:
        return status in {"in_progress", "review"}
    return status == "review_approved"


def _raise_failed_full_ci(
    json_runner: GitHubJsonCommandRunner, **bound: Any
) -> None:
    """Refuse the merge for an unaccepted failed run; only proof makes it red."""

    verdict = classify_failed_full_ci_run(json_runner, **bound)
    red = verdict.kind in {"test_failure", "workflow_drift"}
    raise FinalMergeRevalidationError(
        "final-ci-red" if red else "final-ci-not-green",
        f"PR #{bound['pr_number']} {verdict.detail}; refusing merge.",
        waiting=not red,
    )


def revalidate_before_merge(
    candidate: TaskCandidate,
    settings: Settings,
    runner: CommandRunner,
    *,
    root: Path,
    status_root: Path,
    canonical_state_file: Path | None,
    prior_gate: ReviewGate,
    prior_decision: review_gate.GateDecision,
    prior_pr_number: int | None,
    config: Mapping[str, Any],
    observation_cache: PrObservationCache | None = None,
) -> tuple[Mapping[str, Any], review_gate.GateDecision, CheckSummary]:
    """Re-read canonical authority and the exact live PR immediately before merge."""

    if canonical_state_file is None:
        fresh_state = prior_gate.state
    else:
        try:
            fresh_state = load_json(canonical_state_file, {})
        except (OSError, json.JSONDecodeError) as exc:
            raise FinalMergeRevalidationError(
                "canonical-state-refresh-failed",
                f"Cannot refresh canonical task state before merge: {exc}",
            ) from exc
    if not isinstance(fresh_state, Mapping):
        raise FinalMergeRevalidationError(
            "canonical-state-refresh-failed",
            "Canonical task state is not a JSON object at final merge revalidation.",
        )

    fresh_gate = ReviewGate(
        status_root=status_root,
        state=fresh_state,
        # Unit tests inject immutable audit fixtures. Production leaves this as
        # None, causing the gate to re-read the canonical audit on every call.
        events=prior_gate.events,
    )
    try:
        fresh_pr = fetch_pr_for_task(
            candidate, settings, runner, root=root, bypass_cache=True
        )
    except (AmbiguousPullRequests, CommandFailure, AutoIntegratorError, OSError) as exc:
        raise FinalMergeRevalidationError(
            "final-pr-refresh-failed",
            f"Cannot refresh the exact task PR before merge: {exc}",
        ) from exc
    if fresh_pr is None:
        raise FinalMergeRevalidationError(
            "final-pr-missing",
            "The task PR is no longer open at final merge revalidation.",
        )
    fresh_number = pr_number(fresh_pr)
    if fresh_number != prior_pr_number:
        raise FinalMergeRevalidationError(
            "final-pr-changed",
            f"Task PR changed from #{prior_pr_number} to #{fresh_number} during integration.",
        )
    missing_fields = missing_pr_safety_fields(fresh_pr)
    if missing_fields:
        raise FinalMergeRevalidationError(
            "final-pr-refresh-failed",
            f"PR #{fresh_number} metadata is incomplete; missing required safety fields at final revalidation: "
            f"{', '.join(missing_fields)}.",
        )
    if not isinstance(fresh_pr.get("isDraft"), bool):
        raise FinalMergeRevalidationError(
            "final-pr-refresh-failed",
            f"PR #{fresh_number} metadata is incomplete; non-boolean isDraft at final revalidation.",
        )
    fresh_state = normalize_state(fresh_pr.get("state"))
    if not fresh_state:
        raise FinalMergeRevalidationError(
            "final-pr-refresh-failed",
            f"PR #{fresh_number} metadata is incomplete; state is missing at final revalidation.",
        )
    if fresh_state != "OPEN":
        raise FinalMergeRevalidationError(
            "final-pr-missing",
            f"PR #{fresh_number} is no longer open (state is {fresh_state}) at final revalidation.",
        )
    if not normalize_state(fresh_pr.get("mergeStateStatus")):
        raise FinalMergeRevalidationError(
            "final-pr-refresh-failed",
            f"PR #{fresh_number} metadata is incomplete; missing mergeStateStatus at final revalidation.",
        )
    problem = validate_pr(candidate, fresh_pr, settings)
    if problem:
        raise FinalMergeRevalidationError(
            f"final-{problem.replace('_', '-')}",
            f"PR #{fresh_number} failed final validation: {problem}.",
        )

    fresh_decision = fresh_gate.decide(candidate, fresh_pr, settings)
    if not fresh_decision.allow_merge or not _decision_status_is_eligible(
        fresh_decision
    ):
        raise FinalMergeRevalidationError(
            "final-review-gate-changed",
            f"Canonical merge authority changed during integration: "
            f"{fresh_decision.reason} - {fresh_decision.detail}.",
        )
    for field_name in ("policy", "owner", "reviewer"):
        prior_value = (
            prior_decision.policy
            if field_name == "policy"
            else str(prior_decision.contract.get(field_name) or "")
        )
        fresh_value = (
            fresh_decision.policy
            if field_name == "policy"
            else str(fresh_decision.contract.get(field_name) or "")
        )
        if fresh_value != prior_value:
            raise FinalMergeRevalidationError(
                "final-review-contract-changed",
                f"Canonical task {field_name} changed during integration "
                f"({prior_value!r} -> {fresh_value!r}).",
            )

    prior_head = str(prior_decision.head_oid or "").strip().lower()
    fresh_head = str(fresh_decision.head_oid or "").strip().lower()
    if not review_gate.OID_RE.fullmatch(prior_head) or fresh_head != prior_head:
        raise FinalMergeRevalidationError(
            "final-head-changed",
            f"PR #{fresh_number} head changed during gate/check/smoke validation "
            f"({prior_head or 'missing'} -> {fresh_head or 'missing'}).",
        )

    if has_auto_merge_request(fresh_pr):
        # Revocation, when needed, happens before smoke. Never mutate GitHub
        # authority while holding the canonical state/audit read locks. A new
        # request appearing in the final window is an authority change and the
        # safe outcome is to block after releasing those locks.
        raise FinalMergeRevalidationError(
            "final-auto-merge-armed",
            f"PR #{fresh_number} has an auto-merge request at final revalidation.",
        )

    target_config = config
    if target_config is None:
        try:
            target_config = load_json(DEFAULT_CONFIG, {})
        except Exception:
            target_config = {}
    try:
        review_bridge_is_required, required_checks = (
            orchestrator_common.validate_review_bridge_policy(target_config)
        )
    except (ValueError, TypeError) as exc:
        raise FinalMergeRevalidationError(
            "contradictory-review-bridge-policy",
            f"PR #{fresh_number} has contradictory or invalid review bridge policy: {exc}",
        )

    repo_required_checks = (
        required_checks
        if (candidate.repository_id or "pantheon") == "pantheon"
        else ()
    )
    fresh_checks = integration_status_rollup(
        fresh_pr.get("statusCheckRollup"),
        review_bridge_is_required=review_bridge_is_required,
        required_contexts=repo_required_checks,
    )
    fresh_base = candidate.target_branch or str(fresh_pr.get("baseRefName") or "dev")
    fresh_merge_state = normalize_state(fresh_pr.get("mergeStateStatus"))
    needs_full_ci = _requires_pr_bound_full_ci(
        candidate,
        base=fresh_base,
        review_bridge_is_required=review_bridge_is_required,
        required_contexts=repo_required_checks,
    )
    repo_slug = (
        github_review_bridge.repository_from_pull_request_url(
            str(fresh_pr.get("url") or "")
        )
        or candidate.repository_slug
        or "ajoe734/pantheon"
    )
    fresh_head_branch = str(fresh_pr.get("headRefName") or "") or candidate.branch
    binding = github_review_bridge.ReviewBinding(
        pr=fresh_number or 0,
        head_sha=fresh_head,
        head_branch=fresh_head_branch,
        base=fresh_base,
    )
    # One snapshot: success and failure must be judged from the same reads.
    json_runner = _SnapshotJsonRunner(GitHubJsonCommandRunner(runner, root=root))
    if fresh_checks.state == "red":
        published = published_full_ci_failures(fresh_pr.get("statusCheckRollup"))
        verdict = None
        if needs_full_ci and set(fresh_checks.failing) <= published:
            verdict = judge_published_full_ci_failure(
                json_runner,
                repository=repo_slug,
                binding=binding,
                required_contexts=repo_required_checks,
                published=published,
                observation_cache=observation_cache,
                bypass_workflow_cache=True,
            )
        unproven = verdict is not None and verdict.kind not in {
            "test_failure",
            "workflow_drift",
        }
        raise FinalMergeRevalidationError(
            "final-ci-not-green" if unproven else "final-ci-red",
            f"PR #{fresh_number} checks changed to failing: "
            f"{', '.join(fresh_checks.failing)}."
            + (f" Full CI: {verdict.detail}." if verdict else ""),
            waiting=unproven,
        )
    missing_required: tuple[str, ...] = ()
    if needs_full_ci and fresh_checks.state == "pending":
        missing_required = missing_required_only(
            fresh_pr.get("statusCheckRollup"), fresh_checks, repo_required_checks
        )
        if not (
            set(missing_required) <= set(FULL_CI_REQUIRED_CONTEXTS)
            and fresh_merge_state in FULL_CI_GITHUB_MERGEABLE_STATES
        ):
            missing_required = ()
    # A green rollup is not proof: GitHub reports skipped jobs as passing and the
    # check names carry no PR binding. Only the bound run's jobs authorize.
    if needs_full_ci and (fresh_checks.state == "green" or missing_required):
        dispatch_state = inspect_full_ci_dispatch_state(
            json_runner,
            repository=repo_slug,
            binding=binding,
            observation_cache=observation_cache,
            bypass_workflow_cache=True,
        )
        run_failed = (
            dispatch_state.run_status == "completed"
            and dispatch_state.run_conclusion in FULL_CI_FAILED_CONCLUSIONS
        )
        if dispatch_state.fetched_runs is None or not (
            dispatch_state.is_succeeded or run_failed
        ):
            raise FinalMergeRevalidationError(
                "final-ci-not-green",
                f"PR #{fresh_number} has no confirmed succeeded PR-bound full Branch CI "
                f"run for {fresh_head[:12]} (state={dispatch_state.status}: "
                f"{dispatch_state.detail}).",
                waiting=True,
            )
        bound = {
            "repository": repo_slug,
            "pr_number": fresh_number or 0,
            "head_sha": fresh_head,
            "head_branch": fresh_head_branch,
            "base": fresh_base,
            "required_contexts": repo_required_checks,
            "missing_required": missing_required,
            "runs": dispatch_state.fetched_runs,
            "expected_workflow_id": dispatch_state.workflow_id,
        }
        success_proof, success_reason = confirmed_full_ci_success(json_runner, **bound)
        if not success_proof:
            if run_failed:
                _raise_failed_full_ci(json_runner, **bound)
            raise FinalMergeRevalidationError(
                "final-ci-not-green",
                f"PR #{fresh_number} full Branch CI jobs are not proven for "
                f"{fresh_head[:12]} ({success_reason}).",
                waiting=True,
            )
        if missing_required:
            fresh_checks = CheckSummary(
                "green", fresh_checks.total, (), (), fresh_checks.ignored_diagnostic
            )
    if fresh_checks.state in {"pending", "empty"}:
        raise FinalMergeRevalidationError(
            "final-ci-not-green",
            f"PR #{fresh_number} checks changed to {fresh_checks.state}.",
            waiting=True,
        )
    # GIT_WORKFLOW 2.3.1: full CI merges never go ahead on an UNKNOWN state.
    direct_states = (
        FULL_CI_GITHUB_MERGEABLE_STATES if needs_full_ci else ALLOWED_DIRECT_MERGE_STATES
    )
    if fresh_merge_state and fresh_merge_state not in direct_states:
        raise FinalMergeRevalidationError(
            "final-merge-state-not-direct",
            f"PR #{fresh_number} final mergeStateStatus={fresh_merge_state}; "
            "refusing an auto-merge or merge-queue handoff.",
            waiting=True,
            merge_state=fresh_merge_state,
        )
    return fresh_pr, fresh_decision, fresh_checks


@contextmanager
def final_authority_read_locks(
    *,
    execute: bool,
    canonical_state_file: Path | None,
    status_root: Path,
) -> Iterator[None]:
    """Freeze task-state then approval-audit authority for final merge."""

    if not execute:
        yield
        return
    state_file = canonical_state_file or status_root / "ai-status.json"
    activity_file = status_root / review_gate.ACTIVITY_LOG_NAME
    try:
        with orchestrator_common.canonical_task_state_lock_file(
            state_file, shared=True
        ):
            with orchestrator_common.activity_audit_lock_file(
                activity_file, shared=True
            ):
                yield
    except FinalMergeRevalidationError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        raise FinalMergeRevalidationError(
            "canonical-authority-lock-failed",
            f"Cannot freeze canonical task/review authority before merge: {exc}",
        ) from exc


def unblock_task_id(candidate: TaskCandidate, reason: str) -> str:
    binding = candidate.raw_task.get("delivery_binding")
    binding = binding if isinstance(binding, Mapping) else {}
    return unblock_contract.task_id_from_identity({
        "source_task_id": candidate.task_id,
        "reason": reason,
        "source_task_generation": candidate.raw_task.get("generation", 1),
        "repository_slug": candidate.repository_slug,
        "pr": binding.get("pr") if "pr" in binding else binding.get("pr_number"),
        "head_sha": binding.get("head_sha"),
    })


@dataclass(frozen=True)
class UnblockPublicationOutcome:
    state: Literal["published", "processed", "rejected"]
    task_id: str | None = None


def _write_unblock_request(
    root: Path, payload: Mapping[str, Any]
) -> UnblockPublicationOutcome:
    """Durably publish one immutable, content-addressed supervisor request."""

    encoded = unblock_contract.canonical_bytes(payload)
    request_id = Path(unblock_contract.request_filename(payload)).stem
    inbox = root / UNBLOCK_REQUEST_INBOX
    inbox.mkdir(mode=0o700, parents=True, exist_ok=True)
    destination = inbox / f"{request_id}.json"
    for outcome in ("processed", "rejected"):
        receipt_path = root / unblock_contract.RECEIPT_ROOT / outcome / destination.name
        if not receipt_path.is_file() or receipt_path.is_symlink():
            continue
        try:
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if (
            isinstance(receipt, Mapping)
            and receipt.get("schema") == unblock_contract.RECEIPT_SCHEMA
            and receipt.get("request_sha256") == request_id
            and receipt.get("outcome") == outcome
        ):
            if outcome == "rejected":
                return UnblockPublicationOutcome("rejected")
            expected_task_id = str(payload.get("unblock_task_id") or "")
            if receipt.get("coalesced_identity") == unblock_contract.repair_identity(payload):
                resolved = str(receipt.get("task_id") or "")
                if not resolved.startswith("INTEGRATION-UNBLOCK-"):
                    raise AutoIntegratorError("coalesced unblock receipt task ID is invalid")
                return UnblockPublicationOutcome("processed", resolved)
            if receipt.get("task_id") != expected_task_id:
                raise AutoIntegratorError(
                    "processed unblock receipt task ID differs from request"
                )
            return UnblockPublicationOutcome("processed", expected_task_id)
    if destination.exists():
        if destination.read_bytes() != encoded + b"\n":
            raise AutoIntegratorError("content-addressed unblock request collision")
        return UnblockPublicationOutcome(
            "published", str(payload.get("unblock_task_id") or "")
        )
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{request_id}.", suffix=".tmp", dir=inbox
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(encoded + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, destination)
        directory_fd = os.open(inbox, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if temporary.exists():
            temporary.unlink()
    return UnblockPublicationOutcome(
        "published", str(payload.get("unblock_task_id") or "")
    )


def open_unblock_task(
    candidate: TaskCandidate,
    reason: str,
    detail: str,
    settings: Settings,
    runner: CommandRunner,
    *,
    root: Path,
    execute: bool,
) -> str | None:
    try:
        unblock_contract.require_root_repair_source(candidate.task_id, candidate.raw_task)
        reason = unblock_contract.validate_reason(reason)
    except ValueError as exc:
        print(
            f"auto-integrator: unblock request not published for {candidate.task_id}: {exc}",
            file=sys.stderr,
        )
        return None
    if not (
        unblock_contract.requires_repair_task(reason, candidate.repository_id)
        or unblock_contract.requires_source_reopen(reason, candidate.repository_id)
    ):
        print(
            f"auto-integrator: {candidate.task_id} remains blocked by {reason}; "
            "resolve canonical authority on the source task, no repair task published",
            file=sys.stderr,
        )
        return None
    owner = settings.unblock_owner or candidate.owner
    reviewer = settings.unblock_reviewer or candidate.reviewer
    binding = candidate.raw_task.get("delivery_binding")
    binding = binding if isinstance(binding, Mapping) else {}
    pr_number = binding.get("pr") or binding.get("pr_number")
    head_sha = str(binding.get("head_sha") or "").lower()
    generation = candidate.raw_task.get("generation", 1)
    if (
        isinstance(generation, bool)
        or not isinstance(generation, int)
        or generation < 1
        or isinstance(pr_number, bool)
        or not isinstance(pr_number, int)
        or pr_number < 1
        or not review_gate.OID_RE.fullmatch(head_sha)
    ):
        print(
            f"auto-integrator: unblock request not published for {candidate.task_id}: "
            "canonical delivery binding lacks exact PR/head",
            file=sys.stderr,
        )
        return None
    task_id = unblock_task_id(candidate, reason)
    if not execute:
        return task_id
    runtime_sha = str(settings.command_runtime_sha or "").lower()
    if not review_gate.OID_RE.fullmatch(runtime_sha):
        print(
            "auto-integrator: unblock request not published: "
            "execute authority did not provide an immutable runtime binding",
            file=sys.stderr,
        )
        return None
    status_identity_sha256 = str(settings.status_identity_sha256 or "").lower()
    if not re.fullmatch(r"[0-9a-f]{64}", status_identity_sha256):
        print(
            "auto-integrator: unblock request not published: canonical status identity is missing",
            file=sys.stderr,
        )
        return None
    try:
        outcome = _write_unblock_request(
            root,
            {
            "schema": UNBLOCK_REQUEST_SCHEMA,
            "status_root": str(root.resolve()),
            "status_identity_sha256": status_identity_sha256,
            "command_runtime_sha": runtime_sha,
            "source_task_id": candidate.task_id,
            "source_task_generation": generation,
            "unblock_task_id": task_id,
            "reason": reason,
            "detail": detail[:500],
            "repository_id": candidate.repository_id,
            "repository_slug": candidate.repository_slug,
            "pr": pr_number,
            "head_sha": head_sha,
            "owner": owner,
            "reviewer": reviewer,
            },
        )
    except (OSError, AutoIntegratorError) as exc:
        print(
            f"auto-integrator: unblock request publication failed for {candidate.task_id}: {exc}",
            file=sys.stderr,
        )
        return None
    return outcome.task_id


def _outstanding_behind_return_for_repo(
    repository_slug: str,
    target_branch: str,
    *,
    root: Path,
    state: Mapping[str, Any] | None = None,
) -> str | None:
    if state is None:
        status_file = root / "ai-status.json"
        loaded = (
            load_json(status_file, {})
            if status_file.is_file() and not status_file.is_symlink()
            else {}
        )
        state = loaded if isinstance(loaded, Mapping) else {}
    tasks = {
        str(item.get("id")): item
        for item in (state.get("tasks") or ())
        if isinstance(item, Mapping) and item.get("id")
    }
    processed_dir = root / unblock_contract.RECEIPT_ROOT / "processed"
    if not processed_dir.is_dir() or processed_dir.is_symlink():
        return None
    expected_slug = normalize_github_repo_slug(repository_slug)
    for path in sorted(processed_dir.glob("*.json")):
        if path.is_symlink() or not path.is_file():
            continue
        receipt = load_json(path, {})
        if (
            not isinstance(receipt, Mapping)
            or receipt.get("outcome") != "processed"
            or receipt.get("reason") != unblock_contract.EXACT_HEAD_BEHIND_BASE_REASON
        ):
            continue
        if normalize_github_repo_slug(str(receipt.get("repository_slug") or "")) != expected_slug:
            continue
        source_id = str(receipt.get("source_task_id") or "").strip()
        task = tasks.get(source_id)
        if not isinstance(task, Mapping):
            continue
        if str(task.get("status") or "") not in {"in_progress", "review", "review_approved"}:
            continue
        binding = task.get("delivery_binding")
        task_branch = (
            str(binding.get("base") or "").strip()
            if isinstance(binding, Mapping)
            else ""
        ) or str(task.get("target_branch") or target_branch).strip() or target_branch
        if task_branch != target_branch:
            continue
        returned_gen = receipt.get("source_task_generation", 1)
        current_gen = task.get("generation", 1)
        if (
            isinstance(returned_gen, int)
            and not isinstance(returned_gen, bool)
            and isinstance(current_gen, int)
            and not isinstance(current_gen, bool)
            and current_gen >= returned_gen
        ):
            return source_id
    return None


def route_behind_results(
    candidates: Sequence[TaskCandidate],
    results: Sequence[IntegrationResult],
    settings: Settings,
    runner: CommandRunner,
    *,
    root: Path,
    execute: bool,
    open_unblock: bool = True,
    state: Mapping[str, Any] | None = None,
) -> None:
    """Send at most the oldest BEHIND approved PR per repository back to its owner.

    Mutates ``results`` in place. Uses the existing unblock request path only;
    never pushes or rewrites an approved head. Ordering is by approval time then
    task id, so it does not depend on candidate or dict order. Enforces one
    outstanding BEHIND return per repository and target branch while the
    returned source task remains in_progress, review, or review_approved.
    """

    by_repo: dict[tuple[str, str], list[tuple[Any, str, TaskCandidate, IntegrationResult]]] = {}
    for candidate, result in zip(candidates, results):
        if result.behind_route is None:
            continue
        approved_text, _head = result.behind_route
        approved = review_gate.parse_timestamp(approved_text) if approved_text else None
        sort_key = (approved is None, approved.timestamp() if approved else 0.0)
        by_repo.setdefault(
            (candidate.repository_slug, candidate.target_branch), []
        ).append((sort_key, candidate.task_id, candidate, result))

    for key in sorted(by_repo):
        repo_slug, target_branch = key
        queue = sorted(by_repo[key], key=lambda item: (item[0], item[1]))
        routable: list[tuple[Any, str, TaskCandidate, IntegrationResult]] = []
        for item in queue:
            _, _, candidate, result = item
            try:
                unblock_contract.require_root_repair_source(
                    candidate.task_id, candidate.raw_task
                )
            except ValueError:
                result.detail += (
                    " This task is itself a repair (depth limit 1); waiting for an "
                    "operator to refresh its branch."
                )
                continue
            routable.append(item)
        if not routable:
            continue
        outstanding_id = _outstanding_behind_return_for_repo(
            repo_slug,
            target_branch,
            root=root,
            state=state,
        )
        if outstanding_id is not None and all(
            item[1] != outstanding_id for item in routable
        ):
            for _, _task_id, _, result in routable:
                result.detail += (
                    f" Queued behind outstanding BEHIND return for {outstanding_id}; "
                    "one BEHIND PR is returned per repository and target branch until "
                    "it merges or is no longer open."
                )
            continue
        if outstanding_id is not None:
            selected = next(item for item in routable if item[1] == outstanding_id)
            others = [item for item in routable if item[1] != outstanding_id]
        else:
            selected = routable[0]
            others = routable[1:]
        _, head_id, head_candidate, head_result = selected
        for _, _task_id, _, result in others:
            result.detail += (
                f" Queued behind older approved BEHIND PR for {head_id}; "
                "one BEHIND PR is returned per repository and target branch until "
                "it merges or is no longer open."
            )
        if not open_unblock:
            continue
        detail = (
            f"{head_result.detail} Clean trial merge: returning source task to owner "
            f"via supervisor reopen to merge origin/{head_candidate.target_branch} into "
            "the task branch with no other change and resubmit; reviewer confirms "
            f"git diff origin/{head_candidate.target_branch}...HEAD equals the previously "
            "approved change. The integrator never moves the approved head."
        )
        unblock = open_unblock_task(
            head_candidate,
            "exact-head-behind-base",
            detail,
            settings,
            runner,
            root=root,
            execute=execute,
        )
        if unblock:
            head_result.action = "blocked"
            head_result.detail = detail
            head_result.unblock_task_id = unblock
        else:
            head_result.detail += " Unblock request was not published; waiting for an operator."


def preflight_repository(
    candidate: TaskCandidate,
    runner: CommandRunner,
    target_root: Path,
    *,
    require_standalone_integration: bool = False,
) -> tuple[str, str] | None:
    if not target_root.is_absolute():
        return (
            "invalid-repository-root",
            f"Cannot integrate {candidate.task_id}: repository root for {candidate.repository_id} must be an absolute path ({target_root}).",
        )
    check_fs = getattr(runner, "check_filesystem_paths", True)
    if check_fs and not target_root.is_dir():
        return (
            "missing-repository-checkout",
            f"Cannot integrate {candidate.task_id}: registered repository root for {candidate.repository_id} does not exist: {target_root}.",
        )
    top_proc = runner.run(["git", "rev-parse", "--show-toplevel"], cwd=target_root, check=False)
    if top_proc.returncode != 0:
        return (
            "invalid-git-repository",
            f"Cannot integrate {candidate.task_id}: repository root for {candidate.repository_id} is not a git repository ({target_root}).",
        )
    top_output = top_proc.stdout.strip()
    if check_fs and top_output:
        try:
            top_path = Path(top_output).resolve(strict=False)
            if top_path != target_root.resolve(strict=False):
                return (
                    "invalid-git-repository",
                    f"Cannot integrate {candidate.task_id}: repository root for {candidate.repository_id} is not a git toplevel ({top_path} != {target_root}).",
                )
        except OSError:
            pass
    if require_standalone_integration:
        head_proc = runner.run(
            ["git", "rev-parse", "HEAD"], cwd=target_root, check=False
        )
        head = head_proc.stdout.strip().lower()
        if (
            head_proc.returncode != 0
            or not review_gate.OID_RE.fullmatch(head)
            or target_root.name.lower() != head
        ):
            return (
                "integration-checkout-identity-mismatch",
                f"Cannot integrate {candidate.task_id}: dedicated integration root must be named for its exact HEAD ({target_root.name} != {head or 'missing'}).",
            )
        symbolic_proc = runner.run(
            ["git", "symbolic-ref", "-q", "HEAD"],
            cwd=target_root,
            check=False,
        )
        if symbolic_proc.returncode == 0:
            return (
                "integration-checkout-not-detached",
                f"Cannot integrate {candidate.task_id}: dedicated integration root must have detached HEAD: {target_root}.",
            )
    if check_fs and not _directory_is_writable(target_root):
        return (
            "repository-checkout-not-writable",
            f"Cannot integrate {candidate.task_id}: repository checkout is not writable: {target_root}.",
        )
    common_proc = runner.run(
        ["git", "rev-parse", "--git-common-dir"], cwd=target_root, check=False
    )
    common_raw = common_proc.stdout.strip()
    if common_proc.returncode != 0 or not common_raw:
        return (
            "invalid-git-common-dir",
            f"Cannot integrate {candidate.task_id}: git common dir is unavailable for {target_root}.",
        )
    common_dir = Path(common_raw)
    if not common_dir.is_absolute():
        common_dir = target_root / common_dir
    common_dir = common_dir.resolve(strict=False)
    if require_standalone_integration:
        expected_common = (target_root / ".git").resolve(strict=False)
        if common_dir != expected_common or (check_fs and not expected_common.is_dir()):
            return (
                "integration-checkout-not-standalone",
                f"Cannot integrate {candidate.task_id}: dedicated integration root must own its standalone .git directory ({common_dir} != {expected_common}).",
            )
    if check_fs and (
        not common_dir.is_dir() or not _directory_is_writable(common_dir)
    ):
        return (
            "git-common-dir-not-writable",
            f"Cannot integrate {candidate.task_id}: git common dir is not writable: {common_dir}.",
        )
    status_proc = runner.run(
        ["git", "status", "--porcelain=v1", "--untracked-files=all"],
        cwd=target_root,
        check=False,
    )
    if status_proc.returncode != 0:
        return (
            "repository-status-unavailable",
            f"Cannot integrate {candidate.task_id}: repository status is unavailable for {target_root}.",
        )
    dirty = status_proc.stdout.strip()
    if dirty:
        first_entry = dirty.splitlines()[0][:200]
        return (
            "dirty-repository-checkout",
            f"Cannot integrate {candidate.task_id}: repository checkout is not clean ({first_entry}).",
        )
    expected_slug = normalize_github_repo_slug(candidate.repository_slug)
    if not expected_slug:
        return (
            "missing-repository-slug",
            f"Cannot integrate {candidate.task_id}: repository `{candidate.repository_id}` has no configured GitHub slug.",
        )
    remote_proc = runner.run(["git", "remote", "get-url", "origin"], cwd=target_root, check=False)
    if remote_proc.returncode != 0:
        return (
            "missing-origin-remote",
            f"Cannot integrate {candidate.task_id}: origin remote is unavailable for {candidate.repository_id} at {target_root}.",
        )
    remote_raw = remote_proc.stdout.strip()
    actual_slug = normalize_github_repo_slug(remote_raw)
    is_local_fixture = (
        remote_raw.startswith("/")
        or remote_raw.startswith("file://")
        or (Path(remote_raw).exists() if len(remote_raw) < 260 else False)
    )
    if not is_local_fixture and (not actual_slug or actual_slug != expected_slug):
        return (
            "repository-origin-mismatch",
            f"Cannot integrate {candidate.task_id}: repository origin remote mismatch for {candidate.repository_id} at {target_root} ({actual_slug or 'missing'} != {expected_slug}).",
        )
    return None


def _canonical_task_state_event_path(config: Mapping[str, Any] | None) -> Path | None:
    """The live V2 journal path, only when this process runs in authoritative
    store mode -- mirrors ``scripts/ai_status.py``'s own ``store_mode`` check
    rather than assuming it (SD.md DTG-INT-01 §6.4 point 6).

    The auto-integrator is cron-launched, not supervisor-launched, so it does
    not inherit ``PANTHEON_TASK_STATE_STORE_MODE``/``PANTHEON_TASK_STATE_EVENT_LOG``
    the way a supervisor-spawned worker does; the live config's own
    ``task_state_store`` block is the authoritative source here, matching how
    ``resolve_execute_authority`` already reads ``paths``/``watchdog`` directly
    from the same config rather than assuming an inherited environment. The
    environment variables are checked first only so an explicit override (as
    used in tests) still wins.
    """

    mode = str(os.environ.get("PANTHEON_TASK_STATE_STORE_MODE") or "").strip().lower()
    raw = str(os.environ.get("PANTHEON_TASK_STATE_EVENT_LOG") or "").strip()
    if not mode and not raw and isinstance(config, Mapping):
        store_config = config.get("task_state_store")
        if isinstance(store_config, Mapping):
            mode = str(store_config.get("mode") or "").strip().lower()
            raw = str(store_config.get("event_log") or "").strip()
    if mode != "authoritative" or not raw:
        return None
    path = Path(os.path.expanduser(raw))
    return path if path.is_absolute() else None


def _record_merge_integration_receipt(
    candidate: TaskCandidate,
    *,
    observation: str,
    pr: int | None,
    head_sha: str,
    merge_commit_sha: str,
    status_root: Path,
    status_file: Path | None,
    config: Mapping[str, Any] | None,
    lock_path: Path,
) -> None:
    """Best-effort DTG-INT-01 receipt write after a real merge/reconciliation.

    Never raises: the merge itself already succeeded (or was already
    reconciled) by the time this runs, so a receipt failure must leave the
    task in ``review_approved`` for the next cron to reconcile again
    (SD.md §6.5), not fail the run that just landed real work.
    """

    if config is None or status_file is None or pr is None:
        return
    head_sha = str(head_sha or "").strip().lower()
    merge_commit_sha = str(merge_commit_sha or "").strip().lower()
    if not review_gate.OID_RE.fullmatch(head_sha) or not review_gate.OID_RE.fullmatch(merge_commit_sha):
        print(
            f"auto-integrator: integration_receipt skipped for {candidate.task_id}: "
            "missing exact head or merge commit oid",
            file=sys.stderr,
        )
        return
    raw_generation = candidate.raw_task.get("generation", 1)
    expected_generation = (
        raw_generation
        if isinstance(raw_generation, int) and not isinstance(raw_generation, bool)
        else 1
    )
    binding = integration_receipt.IntegrationBinding(
        repository=candidate.repository_slug,
        target_branch=candidate.target_branch,
        pr=pr,
        head_sha=head_sha,
    )
    held_stat = _get_held_lock_stat(lock_path)
    lock_inode: int | None = held_stat.st_ino if held_stat is not None else None
    lock_device: int | None = held_stat.st_dev if held_stat is not None else None
    authority = integration_receipt.IntegrationAuthority(
        command_root=ROOT,
        command_sha=ROOT.name,
        command_remote=orchestrator_common.status_command_expected_remote(dict(config)),
        command_base_ref=orchestrator_common.status_command_base_ref(dict(config)),
        status_root=status_root,
        lock_path=lock_path,
        lock_schema=LOCK_SCHEMA,
        lock_pid=os.getpid(),
        lock_inode=lock_inode,
        lock_device=lock_device,
    )
    try:
        integration_receipt.record_integration_receipt(
            config=config,
            task_id=candidate.task_id,
            expected_generation=expected_generation,
            expected_delivery_binding=binding,
            observation=observation,
            merge_commit_sha=merge_commit_sha,
            observed_at=orchestrator_common.utc_now(),
            status_file=status_file,
            event_path=_canonical_task_state_event_path(config),
            authority=authority,
        )
    except integration_receipt.IntegrationReceiptError as exc:
        print(
            f"auto-integrator: integration_receipt write failed for {candidate.task_id}: {exc}",
            file=sys.stderr,
        )


def _integrate_candidate_body(
    candidate: TaskCandidate,
    settings: Settings,
    runner: CommandRunner,
    *,
    root: Path | None = None,
    status_root: Path | None = None,
    canonical_state_file: Path | None = None,
    execute: bool = False,
    require_dedicated_integration_path: bool = False,
    open_unblock: bool = True,
    extra_smoke_commands: Sequence[str] = (),
    gate: ReviewGate | None = None,
    config: Mapping[str, Any] | None = None,
    observation_cache: PrObservationCache | None = None,
) -> IntegrationResult:
    gate = gate or ReviewGate()
    status_root_dir = status_root if status_root is not None else gate.status_root
    target_root = root if root is not None else candidate.repository_root

    if require_dedicated_integration_path and not candidate.dedicated_integration_path:
        detail = (
            f"Cannot integrate {candidate.task_id}: repository `{candidate.repository_id}` "
            "has no explicit integration_path; live execution may not use its "
            "worker/source local_path as the merge checkout."
        )
        unblock = (
            open_unblock_task(
                candidate,
                "missing-dedicated-integration-path",
                detail,
                settings,
                runner,
                root=status_root_dir,
                execute=execute,
            )
            if open_unblock
            else None
        )
        return IntegrationResult(
            candidate.task_id,
            "blocked",
            detail,
            unblock_task_id=unblock,
            dry_run=not execute,
            commands=runner.commands[:],
        )

    if candidate.scope_error:
        detail = f"Cannot integrate {candidate.task_id}: {candidate.scope_error}."
        unblock = (
            open_unblock_task(
                candidate,
                "invalid-repository-scope",
                detail,
                settings,
                runner,
                root=status_root_dir,
                execute=execute,
            )
            if open_unblock
            else None
        )
        return IntegrationResult(
            candidate.task_id,
            "blocked",
            detail,
            unblock_task_id=unblock,
            dry_run=not execute,
            commands=runner.commands[:],
        )

    preflight_error = preflight_repository(
        candidate,
        runner,
        target_root,
        require_standalone_integration=require_dedicated_integration_path,
    )
    if preflight_error:
        reason, detail = preflight_error
        unblock = (
            open_unblock_task(
                candidate,
                reason,
                detail,
                settings,
                runner,
                root=status_root_dir,
                execute=execute,
            )
            if open_unblock
            else None
        )
        return IntegrationResult(
            candidate.task_id,
            "blocked",
            detail,
            unblock_task_id=unblock,
            dry_run=not execute,
            commands=runner.commands[:],
        )

    pr_from_unchanged_cache = False
    try:
        if observation_cache is not None:
            observation_cache.clear_last_hit()
            pr = fetch_pr_for_task(
                candidate,
                settings,
                runner,
                root=target_root,
                observation_cache=observation_cache,
            )
            pr_from_unchanged_cache = observation_cache.consume_last_hit(candidate)
        else:
            pr = fetch_pr_for_task(candidate, settings, runner, root=target_root)
    except AmbiguousPullRequests as exc:
        detail = f"{exc}; refusing to choose a head for {candidate.task_id}."
        unblock = (
            open_unblock_task(
                candidate,
                "ambiguous-open-prs",
                detail,
                settings,
                runner,
                root=status_root_dir,
                execute=execute,
            )
            if open_unblock
            else None
        )
        return IntegrationResult(
            candidate.task_id,
            "blocked",
            detail,
            unblock_task_id=unblock,
            dry_run=not execute,
            commands=runner.commands[:],
        )
    except (CommandFailure, AutoIntegratorError, OSError) as exc:
        detail = f"Failed to inspect PR for {candidate.task_id} at {target_root}: {exc}"
        unblock = (
            open_unblock_task(
                candidate,
                "pr-lookup-failed",
                detail,
                settings,
                runner,
                root=status_root_dir,
                execute=execute,
            )
            if open_unblock
            else None
        )
        return IntegrationResult(
            candidate.task_id,
            "blocked",
            detail,
            unblock_task_id=unblock,
            dry_run=not execute,
            commands=runner.commands[:],
        )
    if pr is None:
        if observation_cache is not None:
            observation_cache.evict_task(candidate)
        merged_pr = fetch_pr_for_task(
            candidate, settings, runner, root=target_root, state="merged"
        )
        if merged_pr is not None:
            number = pr_number(merged_pr)
            url = str(merged_pr.get("url") or "")
            problem = validate_pr(candidate, merged_pr, settings)
            if problem:
                detail = f"Merged PR #{number} is not eligible for reconciliation: {problem}."
                unblock = (
                    open_unblock_task(
                        candidate,
                        problem,
                        detail,
                        settings,
                        runner,
                        root=status_root_dir,
                        execute=execute,
                    )
                    if open_unblock
                    else None
                )
                return IntegrationResult(
                    candidate.task_id,
                    "blocked",
                    detail,
                    number,
                    url,
                    unblock,
                    not execute,
                    runner.commands[:],
                )
            oid = pr_merge_commit_oid(merged_pr)
            if not oid:
                detail = f"Merged PR #{number} has no merge commit oid; cannot reconcile {candidate.task_id}."
                unblock = (
                    open_unblock_task(
                        candidate,
                        "merged-pr-no-merge-commit",
                        detail,
                        settings,
                        runner,
                        root=status_root_dir,
                        execute=execute,
                    )
                    if open_unblock
                    else None
                )
                return IntegrationResult(
                    candidate.task_id,
                    "blocked",
                    detail,
                    number,
                    url,
                    unblock,
                    not execute,
                    runner.commands[:],
                )
            if not target_contains_commit(oid, candidate.target_branch, runner, root=target_root):
                detail = (
                    f"Merged PR #{number} merge commit {oid} is not in "
                    f"origin/{candidate.target_branch}; not reconciling."
                )
                return IntegrationResult(
                    candidate.task_id,
                    "waiting",
                    detail,
                    number,
                    url,
                    dry_run=not execute,
                    commands=runner.commands[:],
                )
            merged_decision = gate.decide(candidate, merged_pr, settings)
            if (
                merged_decision.policy == review_gate.POLICY_REVIEW_BEFORE_MERGE
                and not merged_decision.allow_merge
            ):
                # An already-merged PR that the gate would have refused must not
                # be laundered into `done` by the reconciliation path.
                detail = (
                    f"Merged PR #{number} does not satisfy review-before-merge for "
                    f"{candidate.task_id}: {merged_decision.reason} - {merged_decision.detail}."
                )
                unblock = (
                    open_unblock_task(
                        candidate,
                        f"review-gate-{merged_decision.reason.replace('_', '-')}",
                        detail,
                        settings,
                        runner,
                        root=status_root_dir,
                        execute=execute,
                    )
                    if open_unblock
                    else None
                )
                return IntegrationResult(
                    candidate.task_id,
                    "blocked",
                    detail,
                    number,
                    url,
                    unblock,
                    not execute,
                    runner.commands[:],
                )
            if not execute:
                detail = (
                    f"Dry-run: PR #{number} is already merged into {candidate.target_branch}; "
                    f"{post_merge_task_handoff(candidate)}."
                )
                return IntegrationResult(
                    candidate.task_id,
                    "already_merged",
                    detail,
                    number,
                    url,
                    dry_run=True,
                    commands=runner.commands[:],
                )
            _record_merge_integration_receipt(
                candidate,
                observation=integration_receipt.RECEIPT_OBSERVATION_RECONCILED,
                pr=number,
                head_sha=merged_decision.head_oid,
                merge_commit_sha=oid,
                status_root=status_root_dir,
                status_file=canonical_state_file,
                config=config,
                lock_path=settings.lock_path,
            )
            detail = (
                f"PR #{number} is already merged into {candidate.target_branch}; "
                f"{post_merge_task_handoff(candidate)}."
            )
            return IntegrationResult(
                candidate.task_id,
                "already_merged",
                detail,
                number,
                url,
                dry_run=False,
                commands=runner.commands[:],
            )

        detail = f"No open or merged PR found for {candidate.branch} -> {candidate.target_branch}."
        if is_active_merge_then_review(candidate):
            return IntegrationResult(
                candidate.task_id,
                "not_ready",
                f"{detail} Active merge-then-review work has not submitted a PR yet.",
                dry_run=not execute,
                commands=runner.commands[:],
            )
        unblock = (
            open_unblock_task(
                candidate,
                "missing-pr",
                detail,
                settings,
                runner,
                root=status_root_dir,
                execute=execute,
            )
            if open_unblock
            else None
        )
        return IntegrationResult(
            candidate.task_id,
            "blocked",
            detail,
            unblock_task_id=unblock,
            dry_run=not execute,
            commands=runner.commands[:],
        )
    number = pr_number(pr)
    url = str(pr.get("url") or "")
    problem = validate_pr(candidate, pr, settings)
    if problem:
        detail = f"PR #{number} is not eligible: {problem}."
        unblock = (
            open_unblock_task(
                candidate,
                problem,
                detail,
                settings,
                runner,
                root=status_root_dir,
                execute=execute,
            )
            if open_unblock
            else None
        )
        return IntegrationResult(
            candidate.task_id,
            "blocked",
            detail,
            number,
            url,
            unblock,
            not execute,
            runner.commands[:],
        )

    # Canonical review-before-merge gate. This runs before the CI and merge
    # state probes so a premature auto-merge request is revoked immediately
    # rather than after the checks happen to turn green.
    decision = gate.decide(candidate, pr, settings)
    gated = decision.policy == review_gate.POLICY_REVIEW_BEFORE_MERGE
    if not review_gate.OID_RE.fullmatch(str(decision.head_oid or "").strip()):
        detail = (
            f"PR #{number} gate decision does not bind a valid exact head; "
            "refusing gate/check/smoke validation on a branch ref."
        )
        return IntegrationResult(
            candidate.task_id,
            "blocked",
            detail,
            number,
            url,
            dry_run=not execute,
            commands=runner.commands[:],
        )
    # A gated PR must never hold an auto-merge request, whatever the gate went
    # on to decide and whatever GitHub currently thinks of its merge state. PR
    # #4201 sat BEHIND with auto-merge armed and no approval: only the stale
    # base was holding it back, and it would have merged the moment the base
    # caught up. Revoke first, then classify.
    revocation_command_succeeded = False
    revocation_read_error = ""
    revocation_attempted = has_auto_merge_request(pr)
    if revocation_attempted:
        revocation_command_succeeded = disable_auto_merge(
            number, runner, root=target_root, execute=execute
        )
        if execute:
            try:
                live_auto_merge_request = read_auto_merge_request(
                    number, runner, root=target_root
                )
            except AutoIntegratorError as exc:
                revocation_read_error = str(exc)
            else:
                pr = {**pr, "autoMergeRequest": live_auto_merge_request}
    if gated and not decision.allow_merge:
        detail = (
            f"PR #{number} is gated by review-before-merge and not mergeable: "
            f"{decision.reason} - {decision.detail}."
        )
        if revocation_read_error:
            detail += f" {revocation_read_error}."
        elif has_auto_merge_request(pr):
            detail += (
                " Revoked the pending auto-merge request."
                if revocation_command_succeeded and not execute
                else " A pending auto-merge request is still set on this PR."
            )
        unblock = (
            open_unblock_task(
                candidate,
                f"review-gate-{decision.reason.replace('_', '-')}",
                detail,
                settings,
                runner,
                root=status_root_dir,
                execute=execute,
            )
            if open_unblock
            else None
        )
        return IntegrationResult(
            candidate.task_id,
            "blocked",
            detail,
            number,
            url,
            unblock,
            not execute,
            runner.commands[:],
        )

    if revocation_attempted and execute and (
        revocation_read_error or has_auto_merge_request(pr)
    ):
        # The gate approved this head, but the post-revocation readback is
        # unavailable or still shows the merge grant armed. The command's exit
        # status is diagnostic only: a zero can leave the grant armed, while a
        # nonzero can race with another actor that already turned it off.
        # Proceeding would emit a synchronous REST merge while GitHub may
        # independently hold authority to land whatever head stands next.
        # Stop before any merge call is emitted.
        if revocation_read_error:
            reason = revocation_read_error
        elif not revocation_command_succeeded:
            reason = (
                "`gh pr merge --disable-auto` failed and the post-revocation "
                "readback still shows autoMergeRequest armed"
            )
        else:
            reason = "post-revocation readback still shows autoMergeRequest armed"
        detail = (
            f"PR #{number} is approved for head {decision.head_oid} but {reason}, "
            "so a pending auto-merge request may still be armed on it. Refusing "
            "to merge with a standing merge grant; revoke it manually and re-run "
            "the integrator."
        )
        unblock = (
            open_unblock_task(
                candidate,
                "auto-merge-revocation-failed",
                detail,
                settings,
                runner,
                root=status_root_dir,
                execute=execute,
            )
            if open_unblock
            else None
        )
        return IntegrationResult(
            candidate.task_id,
            "blocked",
            detail,
            number,
            url,
            unblock,
            not execute,
            runner.commands[:],
        )

    target_config = config
    if target_config is None:
        try:
            target_config = load_json(DEFAULT_CONFIG, {})
        except Exception:
            target_config = {}
    try:
        review_bridge_is_required, required_checks = (
            orchestrator_common.validate_review_bridge_policy(target_config)
        )
    except (ValueError, TypeError) as exc:
        detail = f"PR #{number} has contradictory or invalid review bridge policy: {exc}"
        return IntegrationResult(
            candidate.task_id,
            "blocked",
            detail,
            number,
            url,
            None,
            not execute,
            runner.commands[:],
        )
    rollup = pr.get("statusCheckRollup")
    repo_required_checks = (
        required_checks
        if (candidate.repository_id or "pantheon") == "pantheon"
        else ()
    )
    checks = integration_status_rollup(
        rollup,
        review_bridge_is_required=review_bridge_is_required,
        required_contexts=repo_required_checks,
    )
    other_failing = [
        c for c in checks.failing if c != github_review_bridge.CANONICAL_REVIEW_CONTEXT
    ]
    published = published_full_ci_failures(rollup)
    published_base = candidate.target_branch or str(pr.get("baseRefName") or "dev")
    if (
        other_failing
        and set(other_failing) <= published
        and _requires_pr_bound_full_ci(
            candidate,
            base=published_base,
            review_bridge_is_required=review_bridge_is_required,
            required_contexts=repo_required_checks,
        )
    ):
        verdict = judge_published_full_ci_failure(
            GitHubJsonCommandRunner(runner, root=target_root),
            repository=github_review_bridge.repository_from_pull_request_url(url)
            or candidate.repository_slug
            or "ajoe734/pantheon",
            binding=github_review_bridge.ReviewBinding(
                pr=number or 0,
                head_sha=decision.head_oid,
                head_branch=str(pr.get("headRefName") or "") or candidate.branch,
                base=published_base,
            ),
            required_contexts=repo_required_checks,
            published=published,
            observation_cache=observation_cache,
        )
        if verdict.kind not in {"test_failure", "workflow_drift"}:
            if observation_cache is not None:
                observation_cache.evict_task(candidate)
            if verdict.kind != "publish_failed":
                return IntegrationResult(
                    candidate.task_id,
                    "waiting",
                    f"PR #{number} shows published full CI failures "
                    f"({', '.join(other_failing)}) that the latest attempt does not "
                    f"prove: {verdict.detail}; waiting.",
                    number,
                    url,
                    dry_run=not execute,
                    commands=runner.commands[:],
                )
            # The tests passed; fall through to the publication-only rerun.
            rollup = [
                item
                for item in rollup
                if not (isinstance(item, Mapping) and item.get("context") in published)
            ]
            checks = integration_status_rollup(
                rollup,
                review_bridge_is_required=review_bridge_is_required,
                required_contexts=repo_required_checks,
            )
            other_failing = []
    if other_failing:
        if observation_cache is not None:
            observation_cache.evict_task(candidate)
        detail = f"PR #{number} has failing checks: {', '.join(checks.failing)}."
        if "Pin dispatch merge base" in other_failing:
            detail += (
                " Full Branch CI merge preparation failed (for example, PR head workflow "
                "blob drifted from merged dev branch-ci.yml / persona-owner-contract.yml or merge conflicted); refresh "
                "the PR branch from dev, push a new head, and re-handoff for review."
            )
        unblock = (
            open_unblock_task(
                candidate,
                "ci-red",
                detail,
                settings,
                runner,
                root=status_root_dir,
                execute=execute,
            )
            if open_unblock
            else None
        )
        return IntegrationResult(
            candidate.task_id,
            "blocked",
            detail,
            number,
            url,
            unblock,
            not execute,
            runner.commands[:],
        )

    if review_bridge_is_required and not is_canonical_review_gate_green(rollup):
        if pr_from_unchanged_cache and observation_cache is not None:
            cached_entry = observation_cache.get_entry(candidate)
            gate_checked_at = (
                cached_entry.get("gate_checked_at") if cached_entry else None
            )
            if (
                cached_entry is not None
                and cached_entry.get("waiting_kind") == "canonical_review_gate_waiting"
                and isinstance(gate_checked_at, (int, float))
                and (observation_cache._now() - float(gate_checked_at))
                < GATE_REDISPATCH_MIN_INTERVAL_SECONDS
                and cached_entry.get("gate_detail")
            ):
                return IntegrationResult(
                    candidate.task_id,
                    "waiting",
                    str(cached_entry["gate_detail"]),
                    number,
                    url,
                    dry_run=not execute,
                    commands=runner.commands[:],
                )
        repo_slug = (
            github_review_bridge.repository_from_pull_request_url(url)
            or candidate.repository_slug
            or "ajoe734/pantheon"
        )
        json_runner = GitHubJsonCommandRunner(runner, root=target_root)
        tag_lookup = make_integrator_tag_lookup(json_runner)
        approve_ref = (
            f"refs/tags/"
            f"{github_review_bridge.review_proof_tag_name(decision=github_review_bridge.APPROVE, head_sha=decision.head_oid)}"
        )
        operator_ref = (
            f"refs/tags/"
            f"{github_review_bridge.operator_acceptance_proof_tag_name(head_sha=decision.head_oid)}"
        )
        reopen_ref = (
            f"refs/tags/"
            f"{github_review_bridge.review_proof_tag_name(decision=github_review_bridge.REOPEN, head_sha=decision.head_oid)}"
        )
        approve_inspection = canonical_review_gate_ci.inspect_proof_tag(
            repository=repo_slug,
            ref=approve_ref,
            expected_head_sha=decision.head_oid,
            lookup=tag_lookup,
        )
        if approve_inspection.is_valid:
            operator_inspection = canonical_review_gate_ci.TagInspection(
                status="confirmed_absent",
                detail="skipped because approve proof tag is valid",
            )
        else:
            operator_inspection = canonical_review_gate_ci.inspect_proof_tag(
                repository=repo_slug,
                ref=operator_ref,
                expected_head_sha=decision.head_oid,
                lookup=tag_lookup,
            )
        reopen_inspection = canonical_review_gate_ci.inspect_proof_tag(
            repository=repo_slug,
            ref=reopen_ref,
            expected_head_sha=decision.head_oid,
            lookup=tag_lookup,
        )
        has_review = approve_inspection.is_valid
        has_operator = operator_inspection.is_valid
        head_branch = str(pr.get("headRefName") or "") or candidate.branch
        base = candidate.target_branch or str(pr.get("baseRefName") or "dev")
        binding = github_review_bridge.ReviewBinding(
            pr=number,
            head_sha=decision.head_oid,
            head_branch=head_branch,
            base=base,
        )
        if (has_review or has_operator) and reopen_inspection.is_absent:
            dispatch_error: str | None = None
            outstanding_wait = outstanding_gate_dispatch_wait(
                json_runner,
                repository=repo_slug,
                head_sha=decision.head_oid,
                observation_cache=observation_cache,
            )
            if execute and outstanding_wait is None:
                try:
                    github_review_bridge._dispatch_canonical_review_gate_workflow(
                        json_runner,
                        repository=repo_slug,
                        binding=binding,
                        required=True,
                    )
                except Exception as exc:
                    dispatch_error = str(exc)

            if dispatch_error:
                detail = (
                    f"PR #{number} canonical review gate check is not green; "
                    f"failed to re-dispatch workflow for verified proof tag at {decision.head_oid[:12]}: "
                    f"{dispatch_error} and waiting for check to complete."
                )
            elif outstanding_wait is not None:
                detail = (
                    f"PR #{number} canonical review gate check is not green; "
                    f"not re-dispatching for verified proof tag at {decision.head_oid[:12]}: "
                    f"{outstanding_wait}; waiting for it to complete."
                )
            else:
                detail = (
                    f"PR #{number} canonical review gate check is not green; "
                    f"{'re-dispatched' if execute else 'would re-dispatch'} workflow "
                    f"for verified proof tag at {decision.head_oid[:12]} and waiting for check to complete."
                )
            if observation_cache is not None and not dispatch_error:
                if pr_from_unchanged_cache:
                    observation_cache.update_gate_check(
                        candidate,
                        gate_checked_at=observation_cache._now(),
                        gate_detail=detail,
                    )
                else:
                    seeded = _seed_waiting_etags(candidate, pr, runner, root=target_root)
                    if seeded is not None:
                        observation_cache.record_waiting_entry(
                            candidate,
                            pr,
                            etags=seeded,
                            waiting_kind="canonical_review_gate_waiting",
                            gate_checked_at=observation_cache._now(),
                            gate_detail=detail,
                        )
            return IntegrationResult(
                candidate.task_id,
                "waiting",
                detail,
                number,
                url,
                dry_run=not execute,
                commands=runner.commands[:],
            )
        if (
            approve_inspection.is_absent
            and operator_inspection.is_absent
            and reopen_inspection.is_absent
        ):
            reviewer_approval = _exact_head_independent_reviewer_approval(
                candidate, gate, decision, pr_number=number
            )
            if reviewer_approval is not None:
                reviewer_actor, approval_message = reviewer_approval
                review_identity = orchestrator_common.github_review_identity(target_config)
                publish_error: str | None = None
                if execute:
                    try:
                        github_review_bridge.bridge_review_decision(
                            repository=repo_slug,
                            task_id=candidate.task_id,
                            actor=reviewer_actor,
                            decision=github_review_bridge.APPROVE,
                            message=approval_message,
                            binding=binding,
                            identity=review_identity,
                            runner=json_runner,
                        )
                    except Exception as exc:
                        publish_error = str(exc)

                if publish_error:
                    detail = (
                        f"PR #{number} canonical review gate check is not green; "
                        f"failed to publish approve proof for {decision.head_oid[:12]} "
                        f"by {reviewer_actor}: {publish_error} and waiting for check to complete."
                    )
                else:
                    detail = (
                        f"PR #{number} canonical review gate check is not green; "
                        f"{'published' if execute else 'would publish'} approve proof "
                        f"for {decision.head_oid[:12]} by {reviewer_actor} and dispatched workflow; "
                        f"waiting for check to complete."
                    )
                return IntegrationResult(
                    candidate.task_id,
                    "waiting",
                    detail,
                    number,
                    url,
                    dry_run=not execute,
                    commands=runner.commands[:],
                )

        # Only a confirmed reopen proof returns the source for the gate alone;
        # substantive failures already returned above. Anything else is
        # re-read on the next pass against the same head.
        if gated and checks.state != "green" and not reopen_inspection.is_valid:
            problems = [
                f"{name} proof tag {inspection.status}: {inspection.detail}"
                for name, inspection in (
                    ("approve", approve_inspection),
                    ("operator-accept", operator_inspection),
                    ("reopen", reopen_inspection),
                )
                if not (inspection.is_valid or inspection.is_absent)
            ]
            reason = "; ".join(problems) or (
                "no proof tag and no independent reviewer approval to publish one from"
            )
            return IntegrationResult(
                candidate.task_id,
                "waiting",
                f"PR #{number} canonical review gate check is not green for "
                f"{decision.head_oid[:12]}: {reason}; waiting without returning the source.",
                number,
                url,
                dry_run=not execute,
                commands=runner.commands[:],
            )

    if checks.state == "red":
        if observation_cache is not None:
            observation_cache.evict_task(candidate)
        detail = f"PR #{number} has failing checks: {', '.join(checks.failing)}."
        unblock = (
            open_unblock_task(
                candidate,
                "ci-red",
                detail,
                settings,
                runner,
                root=status_root_dir,
                execute=execute,
            )
            if open_unblock
            else None
        )
        return IntegrationResult(
            candidate.task_id,
            "blocked",
            detail,
            number,
            url,
            unblock,
            not execute,
            runner.commands[:],
        )
    base = candidate.target_branch or str(pr.get("baseRefName") or "dev")
    if _requires_pr_bound_full_ci(
        candidate,
        base=base,
        review_bridge_is_required=review_bridge_is_required,
        required_contexts=repo_required_checks,
    ):
        if checks.state in {"pending", "empty"} and (
            incomplete_rollup_checks(rollup) or pr_from_unchanged_cache
        ):
            detail = f"PR #{number} checks are {checks.state}; not merging."
            detail += ignored_diagnostic_note(checks)
            return IntegrationResult(
                candidate.task_id,
                "waiting",
                detail,
                number,
                url,
                dry_run=not execute,
                commands=runner.commands[:],
            )
        missing_full = missing_full_ci_contexts(rollup, repo_required_checks)
        repo_slug = (
            github_review_bridge.repository_from_pull_request_url(url)
            or candidate.repository_slug
            or "ajoe734/pantheon"
        )
        head_branch = str(pr.get("headRefName") or "") or candidate.branch
        binding = github_review_bridge.ReviewBinding(
            pr=number or 0,
            head_sha=decision.head_oid,
            head_branch=head_branch,
            base=base,
        )
        json_runner = GitHubJsonCommandRunner(runner, root=target_root)
        dispatch_state = inspect_full_ci_dispatch_state(
            json_runner,
            repository=repo_slug,
            binding=binding,
            observation_cache=observation_cache,
        )
        if dispatch_state.is_succeeded and checks.state in {"pending", "green"}:
            missing_required = missing_required_only(
                rollup, checks, repo_required_checks
            )
            # Green check names are not proof either; see the merge lock.
            if checks.state == "green" or (
                missing_required
                and set(missing_required) <= set(FULL_CI_REQUIRED_CONTEXTS)
                and normalize_state(pr.get("mergeStateStatus"))
                in FULL_CI_GITHUB_MERGEABLE_STATES
            ):
                success_proof, success_reason = None, "runs snapshot unavailable"
                if dispatch_state.fetched_runs is not None:
                    success_proof, success_reason = confirmed_full_ci_success(
                        json_runner,
                        repository=repo_slug,
                        pr_number=number or 0,
                        head_sha=decision.head_oid,
                        head_branch=head_branch,
                        base=base,
                        required_contexts=repo_required_checks,
                        missing_required=missing_required,
                        runs=dispatch_state.fetched_runs,
                        expected_workflow_id=dispatch_state.workflow_id,
                    )
                if not success_proof:
                    if observation_cache is not None and (
                        success_reason.startswith("state is unknown")
                        or success_reason.startswith("GraphQL ")
                        or success_reason in {
                            "runs snapshot unavailable",
                            "job list is truncated",
                            "a job of the latest run is not completed",
                            "a job belongs to another run, attempt or head",
                        }
                    ):
                        observation_cache.evict_task(candidate)
                    detail = f"PR #{number} checks are {checks.state}; not merging. "
                    if missing_required:
                        detail += f"Unreported {', '.join(missing_required)}; "
                    detail += f"full CI: {success_reason}."
                    detail += ignored_diagnostic_note(checks)
                    return IntegrationResult(
                        candidate.task_id,
                        "waiting",
                        detail,
                        number,
                        url,
                        dry_run=not execute,
                        commands=runner.commands[:],
                    )
                checks = CheckSummary(
                    "green", checks.total, (), (), checks.ignored_diagnostic
                )
        publication_proven = False
        if (
            not dispatch_state.is_succeeded
            and dispatch_state.fetched_runs is not None
            and dispatch_state.run_status == "completed"
            and dispatch_state.run_conclusion
            in github_review_bridge.FULL_CI_DISPATCH_TERMINAL_RETRYABLE_CONCLUSIONS
        ):
            missing_required = missing_required_only(
                rollup, checks, repo_required_checks
            )
            verdict = classify_failed_full_ci_run(
                json_runner,
                runs=dispatch_state.fetched_runs,
                repository=repo_slug,
                pr_number=number or 0,
                head_sha=decision.head_oid,
                head_branch=head_branch,
                base=base,
                required_contexts=repo_required_checks,
                missing_required=missing_required,
                expected_workflow_id=dispatch_state.workflow_id,
            )
            prefix = f"PR #{number} checks are {checks.state}; not merging. "
            if missing_required:
                prefix += f"Unreported {', '.join(missing_required)}; "

            def stopped(action: str, detail: str, unblock: str | None = None):
                return IntegrationResult(
                    candidate.task_id,
                    action,
                    detail + ignored_diagnostic_note(checks),
                    number,
                    url,
                    unblock,
                    not execute,
                    runner.commands[:],
                )

            if verdict.kind in {"test_failure", "workflow_drift"}:
                if observation_cache is not None:
                    observation_cache.evict_task(candidate)
                detail = f"PR #{number} {verdict.detail}."
                unblock = (
                    open_unblock_task(
                        candidate,
                        "ci-red",
                        detail,
                        settings,
                        runner,
                        root=status_root_dir,
                        execute=execute,
                    )
                    if open_unblock
                    else None
                )
                return stopped("blocked", detail, unblock)
            if verdict.kind == "unknown":
                if observation_cache is not None:
                    observation_cache.evict_task(candidate)
                return stopped("waiting", f"{prefix}full CI: {verdict.detail}.")
            cooling = (
                dispatch_state.status != github_review_bridge.FULL_CI_STATUS_NOT_DISPATCHED
            )
            if verdict.kind == "publish_failed":
                merge_state_now = normalize_state(pr.get("mergeStateStatus"))
                if not missing_required or merge_state_now in FULL_CI_GITHUB_MERGEABLE_STATES:
                    publication_proven = True
                    if missing_required and checks.state == "pending":
                        checks = CheckSummary(
                            "green", checks.total, (), (), checks.ignored_diagnostic
                        )
                elif verdict.run_attempt >= FULL_CI_PUBLISH_MAX_ATTEMPTS:
                    return stopped(
                        "blocked",
                        f"{prefix}{verdict.detail}; publication retry budget exhausted, "
                        "operator action required.",
                    )
                elif cooling:
                    return stopped(
                        "waiting",
                        f"{prefix}{verdict.detail}; waiting out the retry cooldown "
                        "of Branch CI Gate publication.",
                    )
                else:
                    if execute:
                        try:
                            json_runner.run_json(
                                [
                                    "gh",
                                    "api",
                                    "--method",
                                    "POST",
                                    f"repos/{repo_slug}/actions/jobs/"
                                    f"{verdict.publish_job_id}/rerun",
                                ]
                            )
                        except Exception as exc:
                            if observation_cache is not None:
                                observation_cache.evict_task(candidate)
                            return stopped(
                                "waiting",
                                f"{prefix}{verdict.detail}; failed to dispatch the "
                                f"publication rerun: {exc}; waiting to retry.",
                            )
                    return stopped(
                        "waiting",
                        f"{prefix}{verdict.detail}; "
                        f"{'re-ran' if execute else 'would re-run'} only the Branch CI "
                        "Gate publication job.",
                    )
            else:
                spent = unproven_full_ci_attempts(
                    dispatch_state.fetched_runs,
                    pr_number=number or 0,
                    head_sha=decision.head_oid,
                    head_branch=head_branch,
                )
                if spent >= FULL_CI_UNPROVEN_MAX_ATTEMPTS:
                    return stopped(
                        "blocked",
                        f"{prefix}full CI: {verdict.detail}; recovery budget exhausted "
                        f"after {spent} attempts, operator action required.",
                    )
                if cooling:
                    return stopped("waiting", f"{prefix}full CI: {verdict.detail}.")
        if not dispatch_state.is_succeeded and not publication_proven:
            context_note = (
                f"Full Branch CI checks ({', '.join(missing_full)}) are unreported"
                if missing_full
                else (
                    f"no confirmed succeeded PR-bound Branch CI Gate run for "
                    f"PR #{number} ({decision.head_oid[:12]})"
                )
            )
            if dispatch_state.status == github_review_bridge.FULL_CI_STATUS_DISPATCHED:
                detail = (
                    f"PR #{number} checks are {checks.state}; not merging. "
                    f"{context_note}; not re-dispatching full Branch CI for "
                    f"{decision.head_oid[:12]}: {dispatch_state.detail}; waiting."
                )
                detail += ignored_diagnostic_note(checks)
                return IntegrationResult(
                    candidate.task_id,
                    "waiting",
                    detail,
                    number,
                    url,
                    dry_run=not execute,
                    commands=runner.commands[:],
                )
            if dispatch_state.status == github_review_bridge.FULL_CI_STATUS_UNKNOWN:
                if observation_cache is not None:
                    observation_cache.evict_task(candidate)
                detail = (
                    f"PR #{number} checks are {checks.state}; not merging. "
                    f"{context_note}; full Branch CI dispatch state is unknown "
                    f"({dispatch_state.detail}); waiting to re-check without re-dispatching."
                )
                detail += ignored_diagnostic_note(checks)
                return IntegrationResult(
                    candidate.task_id,
                    "waiting",
                    detail,
                    number,
                    url,
                    dry_run=not execute,
                    commands=runner.commands[:],
                )
            if dispatch_state.status == github_review_bridge.FULL_CI_STATUS_UNSUPPORTED:
                detail = (
                    f"PR #{number} checks are {checks.state}; not merging. "
                    f"{context_note}; cannot verify PR-bound Branch CI Gate "
                    f"({dispatch_state.detail}); waiting."
                )
                detail += ignored_diagnostic_note(checks)
                return IntegrationResult(
                    candidate.task_id,
                    "waiting",
                    detail,
                    number,
                    url,
                    dry_run=not execute,
                    commands=runner.commands[:],
                )
            dispatch_error: str | None = None
            incompatible_head_error: str | None = None
            dispatched = False
            already_running: str | None = None
            if execute:
                try:
                    outcome = github_review_bridge.dispatch_branch_ci_if_needed(
                        json_runner,
                        repository=repo_slug,
                        binding=binding,
                        prechecked_state=dispatch_state,
                        # Only this caller has classified the earlier run and
                        # applied the cooldown and attempt budget.
                        recover=True,
                    )
                except Exception as exc:
                    dispatch_error = str(exc)
                else:
                    if outcome.status == "dispatched_now":
                        dispatched = True
                    elif outcome.status == "dispatched":
                        already_running = outcome.detail
                    elif (
                        outcome.status
                        == github_review_bridge.FULL_CI_OUTCOME_INCOMPATIBLE_HEAD
                    ):
                        incompatible_head_error = outcome.detail
                    elif outcome.status != "unsupported":
                        dispatch_error = outcome.detail
            if already_running:
                detail = (
                    f"PR #{number} checks are {checks.state}; not merging. "
                    f"{context_note}; not re-dispatching full Branch CI for "
                    f"{decision.head_oid[:12]}: {already_running}; waiting."
                )
                detail += ignored_diagnostic_note(checks)
                return IntegrationResult(
                    candidate.task_id,
                    "waiting",
                    detail,
                    number,
                    url,
                    dry_run=not execute,
                    commands=runner.commands[:],
                )
            if incompatible_head_error:
                if observation_cache is not None:
                    observation_cache.evict_task(candidate)
                detail = incompatible_head_error + ignored_diagnostic_note(checks)
                unblock = (
                    open_unblock_task(
                        candidate,
                        "ci-red",
                        detail,
                        settings,
                        runner,
                        root=status_root_dir,
                        execute=execute,
                    )
                    if open_unblock
                    else None
                )
                return IntegrationResult(
                    candidate.task_id,
                    "blocked",
                    detail,
                    number,
                    url,
                    unblock,
                    not execute,
                    runner.commands[:],
                )
            if dispatch_error:
                if observation_cache is not None:
                    observation_cache.evict_task(candidate)
                detail = (
                    f"PR #{number} checks are {checks.state}; not merging. "
                    f"{context_note}; failed to dispatch Branch CI Gate for "
                    f"{decision.head_oid[:12]}: {dispatch_error}; waiting to retry."
                )
                detail += ignored_diagnostic_note(checks)
                return IntegrationResult(
                    candidate.task_id,
                    "waiting",
                    detail,
                    number,
                    url,
                    dry_run=not execute,
                    commands=runner.commands[:],
                )
            if dispatched or not execute:
                action = "dispatched" if execute else "would dispatch"
                detail = (
                    f"PR #{number} checks are {checks.state}; not merging. "
                    f"{context_note}; {action} Branch CI Gate for "
                    f"{decision.head_oid[:12]} and waiting for completion."
                )
                detail += ignored_diagnostic_note(checks)
                return IntegrationResult(
                    candidate.task_id,
                    "waiting",
                    detail,
                    number,
                    url,
                    dry_run=not execute,
                    commands=runner.commands[:],
                )
    if checks.state in {"pending", "empty"}:
        detail = f"PR #{number} checks are {checks.state}; not merging."
        detail += ignored_diagnostic_note(checks)
        return IntegrationResult(
            candidate.task_id,
            "waiting",
            detail,
            number,
            url,
            dry_run=not execute,
            commands=runner.commands[:],
        )

    merge_state = normalize_state(pr.get("mergeStateStatus"))
    if merge_state == "UNKNOWN" and _requires_pr_bound_full_ci(
        candidate,
        base=candidate.target_branch or str(pr.get("baseRefName") or "dev"),
        review_bridge_is_required=review_bridge_is_required,
        required_contexts=repo_required_checks,
    ):
        if observation_cache is not None:
            observation_cache.evict_task(candidate)
        return IntegrationResult(
            candidate.task_id,
            "waiting",
            f"PR #{number} mergeStateStatus=UNKNOWN; waiting for GitHub to settle.",
            number,
            url,
            dry_run=not execute,
            commands=runner.commands[:],
        )
    if merge_state == "BLOCKED":
        incomplete = incomplete_rollup_checks(pr.get("statusCheckRollup"))
        if incomplete:
            detail = (
                f"PR #{number} mergeStateStatus=BLOCKED while checks are still "
                f"incomplete ({', '.join(incomplete)}); waiting."
            )
            return IntegrationResult(
                candidate.task_id,
                "waiting",
                detail,
                number,
                url,
                dry_run=not execute,
                commands=runner.commands[:],
            )
    if merge_state and merge_state not in ALLOWED_PRE_REBASE_MERGE_STATES:
        detail = f"PR #{number} is not eligible: mergeStateStatus={merge_state}."
        unblock = (
            open_unblock_task(
                candidate,
                f"merge-state-{merge_state.lower()}",
                detail,
                settings,
                runner,
                root=status_root_dir,
                execute=execute,
            )
            if open_unblock
            else None
        )
        return IntegrationResult(
            candidate.task_id,
            "blocked",
            detail,
            number,
            url,
            unblock,
            not execute,
            runner.commands[:],
        )

    try:
        pushed, rebase_status = run_rebase_smoke(
            candidate,
            settings,
            runner,
            root=target_root,
            execute=execute,
            extra_smoke_commands=extra_smoke_commands,
            # Every policy is bound to the exact PR head whose gate/checks are
            # being evaluated. The sole merge owner never rewrites task heads.
            allow_push=False,
            exact_head=decision.head_oid,
            head_branch=str(pr.get("headRefName") or "").strip(),
        )
    except CommandFailure as exc:
        detail = f"Local smoke or git command failed for PR #{number}: {exc.output.strip() or exc.args_rendered}"
        unblock = (
            open_unblock_task(
                candidate,
                "smoke-failed",
                detail,
                settings,
                runner,
                root=status_root_dir,
                execute=execute,
            )
            if open_unblock
            else None
        )
        return IntegrationResult(
            candidate.task_id,
            "blocked",
            detail,
            number,
            url,
            unblock,
            not execute,
            runner.commands[:],
        )

    if rebase_status == "rebase_conflict":
        detail = f"PR #{number} does not rebase cleanly onto {candidate.target_branch}."
        unblock = (
            open_unblock_task(
                candidate,
                "rebase-conflict",
                detail,
                settings,
                runner,
                root=status_root_dir,
                execute=execute,
            )
            if open_unblock
            else None
        )
        return IntegrationResult(
            candidate.task_id,
            "blocked",
            detail,
            number,
            url,
            unblock,
            not execute,
            runner.commands[:],
        )

    if rebase_status == "exact_head_missing":
        detail = (
            f"PR #{number} passed the review gate without an exact approved head; "
            "refusing to smoke or merge an unbound branch ref."
        )
        unblock = (
            open_unblock_task(
                candidate,
                "exact-head-missing",
                detail,
                settings,
                runner,
                root=status_root_dir,
                execute=execute,
            )
            if open_unblock
            else None
        )
        return IntegrationResult(
            candidate.task_id,
            "blocked",
            detail,
            number,
            url,
            unblock,
            not execute,
            runner.commands[:],
        )

    if rebase_status == "rebase_required":
        detail = (
            f"PR #{number} needs a refreshed head to land on {candidate.target_branch}; "
            f"the integrator will not rewrite exact head {decision.head_oid}. "
            "Owner refreshes the branch before another integration pass."
        )
        return IntegrationResult(
            candidate.task_id,
            "waiting",
            detail,
            number,
            url,
            dry_run=not execute,
            commands=runner.commands[:],
        )

    if rebase_status == "exact_head_merge_conflict":
        # A real conflict, not mere staleness: merging the current dev tip
        # into the approved head does not apply cleanly. Rebasing to fix it
        # would move the head past what the reviewer saw, so this genuinely
        # needs the owner, not another wait cycle.
        detail = (
            f"PR #{number}'s evaluated head {decision.head_oid} no longer merges cleanly "
            f"with {candidate.target_branch}; a real conflict, not just staleness. "
            "Owner resolves it (new commit, new review) rather than waiting it out."
        )
        unblock = (
            open_unblock_task(
                candidate,
                "exact-head-merge-conflict",
                detail,
                settings,
                runner,
                root=status_root_dir,
                execute=execute,
            )
            if open_unblock
            else None
        )
        return IntegrationResult(
            candidate.task_id,
            "blocked",
            detail,
            number,
            url,
            unblock,
            not execute,
            runner.commands[:],
        )

    if pushed:
        detail = (
            f"Internal safety error: integration attempted to rewrite {candidate.branch}; "
            "refusing any auto-merge handoff."
        )
        return IntegrationResult(
            candidate.task_id,
            "blocked",
            detail,
            number,
            url,
            dry_run=not execute,
            commands=runner.commands[:],
        )

    merge_proc: subprocess.CompletedProcess[str] | None = None
    try:
        # Lock order is outer auto-integrator EX, then task-state SH, then
        # activity-audit SH. The live PR refresh, fresh gate/check readback and
        # synchronous exact-head merge are one indivisible authority window.
        with final_authority_read_locks(
            execute=execute,
            canonical_state_file=canonical_state_file,
            status_root=status_root_dir,
        ):
            with bounded_runner_timeout(runner, FINAL_MERGE_TIMEOUT_SECONDS):
                pr, decision, checks = revalidate_before_merge(
                    candidate,
                    settings,
                    runner,
                    root=target_root,
                    status_root=status_root_dir,
                    canonical_state_file=canonical_state_file,
                    prior_gate=gate,
                    prior_decision=decision,
                    prior_pr_number=number,
                    config=config,
                    observation_cache=observation_cache,
                )
                if execute:
                    merge_proc = runner.run(
                        merge_command(
                            candidate, number or 0, exact_head=decision.head_oid
                        ),
                        cwd=target_root,
                        check=False,
                        timeout=FINAL_MERGE_TIMEOUT_SECONDS,
                    )
    except FinalMergeRevalidationError as exc:
        # Canonical locks have exited before any task-state mutation below.
        action = "waiting" if exc.waiting else "blocked"
        detail = f"PR #{number} failed final merge revalidation: {exc.detail}"
        if (
            exc.reason == "final-merge-state-not-direct"
            and exc.merge_state == BEHIND_MERGE_STATE
            and gated
            and rebase_status == "exact_head_verified_clean"
        ):
            # Approved, green and merely stale (clean trial merge): defer to
            # the per-repository routing step so only the oldest is sent back.
            return IntegrationResult(
                candidate.task_id,
                "waiting",
                detail,
                number,
                url,
                None,
                not execute,
                runner.commands[:],
                behind_route=(str(decision.approved_at or ""), decision.head_oid),
            )
        unblock = (
            open_unblock_task(
                candidate,
                exc.reason,
                detail,
                settings,
                runner,
                root=status_root_dir,
                execute=execute,
            )
            if action == "blocked" and open_unblock
            else None
        )
        return IntegrationResult(
            candidate.task_id,
            action,
            detail,
            number,
            url,
            unblock,
            not execute,
            runner.commands[:],
        )
    except subprocess.TimeoutExpired:
        detail = (
            f"PR #{number}'s final authority refresh or synchronous exact-head "
            f"REST merge timed out after "
            f"{FINAL_MERGE_TIMEOUT_SECONDS:g}s; its outcome is unknown and must "
            "be refreshed before any retry."
        )
        unblock = (
            open_unblock_task(
                candidate,
                "final-authority-timeout",
                detail,
                settings,
                runner,
                root=status_root_dir,
                execute=execute,
            )
            if open_unblock
            else None
        )
        return IntegrationResult(
            candidate.task_id,
            "blocked",
            detail,
            number,
            url,
            unblock,
            False,
            runner.commands[:],
        )

    if not execute:
        if gated:
            authority = str(decision.approval.get("authority") or "").strip()
            accepted_by = (
                f"accepted by Human/Ops at {decision.approved_at} through its distinct "
                "exact-head operator acceptance"
                if authority == "operator_exact_head"
                else (
                    f"approved by {decision.contract.get('reviewer')} at "
                    f"{decision.approved_at}"
                )
            )
            detail = (
                f"Dry-run: PR #{number} is green, {rebase_status}, and {accepted_by} "
                f"for exact head "
                f"{decision.head_oid}; would merge that exact head."
            )
        else:
            detail = (
                f"Dry-run: PR #{number} is green, {rebase_status}, and its "
                f"merge-then-review contract still permits exact head {decision.head_oid}; "
                "would merge that exact head directly."
            )
        detail += ignored_diagnostic_note(checks)
        return IntegrationResult(
            candidate.task_id,
            "would_merge",
            detail,
            number,
            url,
            dry_run=True,
            commands=runner.commands[:],
        )

    if merge_proc is None:
        raise AutoIntegratorError("live merge returned without a REST response")
    try:
        merge_payload = json.loads(merge_proc.stdout or "{}")
    except json.JSONDecodeError:
        merge_payload = {}
    merged_synchronously = (
        merge_proc.returncode == 0
        and isinstance(merge_payload, Mapping)
        and merge_payload.get("merged") is True
    )
    if not merged_synchronously:
        api_message = ""
        if isinstance(merge_payload, Mapping):
            api_message = str(merge_payload.get("message") or "").strip()
        api_message = (
            api_message
            or merge_proc.stderr.strip()
            or "GitHub did not return merged=true"
        )
        detail = (
            f"PR #{number}'s synchronous exact-head merge was refused: {api_message}. "
            "No auto-merge or merge-queue request was created; retry after the "
            "repository becomes directly mergeable."
        )
        return IntegrationResult(
            candidate.task_id,
            "waiting",
            detail,
            number,
            url,
            dry_run=False,
            commands=runner.commands[:],
        )
    _record_merge_integration_receipt(
        candidate,
        observation=integration_receipt.RECEIPT_OBSERVATION_PERFORMED_MERGE,
        pr=number,
        head_sha=decision.head_oid,
        merge_commit_sha=str(merge_payload.get("sha") or "") if isinstance(merge_payload, Mapping) else "",
        status_root=status_root_dir,
        status_file=canonical_state_file,
        config=config,
        lock_path=settings.lock_path,
    )
    if observation_cache is not None:
        observation_cache.invalidate_target_branch(
            candidate.repository_slug, candidate.target_branch
        )
    operator_acceptance = candidate.raw_task.get("operator_acceptance")
    is_operator_exact_head = isinstance(operator_acceptance, Mapping) and str(
        operator_acceptance.get("mode") or ""
    ).strip() == "operator_exact_head"
    if gated:
        acceptance_label = (
            "Human/Ops exact-head accepted"
            if is_operator_exact_head
            else "reviewer-approved"
        )
        detail = (
            f"Merged the {acceptance_label} head {decision.head_oid} of PR #{number} into "
            f"{candidate.target_branch}; {post_merge_task_handoff(candidate)}."
        )
    else:
        detail = (
            f"Merged PR #{number} into {candidate.target_branch}; "
            f"{post_merge_task_handoff(candidate)}."
        )
    detail += ignored_diagnostic_note(checks)
    return IntegrationResult(
        candidate.task_id,
        "merged",
        detail,
        number,
        url,
        dry_run=False,
        commands=runner.commands[:],
    )


def integrate_candidate(
    candidate: TaskCandidate,
    settings: Settings,
    runner: CommandRunner,
    *,
    root: Path | None = None,
    status_root: Path | None = None,
    canonical_state_file: Path | None = None,
    execute: bool = False,
    require_dedicated_integration_path: bool = False,
    open_unblock: bool = True,
    extra_smoke_commands: Sequence[str] = (),
    gate: ReviewGate | None = None,
    config: Mapping[str, Any] | None = None,
    observation_cache: PrObservationCache | None = None,
) -> IntegrationResult:
    """Wrapper ensuring fresh waiting returns (incl. early full-CI waits) seed ETags."""
    target_root = root if root is not None else candidate.repository_root
    if observation_cache is not None:
        observation_cache.begin_candidate_pass(candidate)
    result = _integrate_candidate_body(
        candidate,
        settings,
        runner,
        root=root,
        status_root=status_root,
        canonical_state_file=canonical_state_file,
        execute=execute,
        require_dedicated_integration_path=require_dedicated_integration_path,
        open_unblock=open_unblock,
        extra_smoke_commands=extra_smoke_commands,
        gate=gate,
        config=config,
        observation_cache=observation_cache,
    )
    if observation_cache is not None:
        observation_cache.finalize_candidate_pass(
            candidate, result, runner, root=target_root
        )
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Safely integrate review_approved task PRs into dev.")
    parser.add_argument("--execute", action="store_true", help="Mutate git/GitHub/task state. Default is dry-run.")
    parser.add_argument("--task-id", help="Limit to one task id.")
    parser.add_argument(
        "--status-file",
        type=Path,
        default=None,
        help="Explicit status file. Defaults to ai-status.json under PANTHEON_STATUS_ROOT or repository root.",
    )
    parser.add_argument(
        "--config-file",
        type=Path,
        default=None,
        help="Explicit config file. Defaults to .orchestrator/config.json under PANTHEON_STATUS_ROOT or repository root.",
    )
    parser.add_argument("--max-tasks", type=int, help="Override max tasks per run.")
    parser.add_argument("--smoke-command", action="append", default=[], help="Extra or replacement smoke command.")
    parser.add_argument("--skip-smoke", action="store_true", help="Do not run configured smoke commands.")
    parser.add_argument(
        "--no-lock",
        action="store_true",
        help="Skip the integration lock for isolated dry-run tests only; incompatible with --execute.",
    )
    parser.add_argument("--no-open-unblock", action="store_true", help="Do not create unblock tasks for blockers.")
    parser.add_argument(
        "--cache-file",
        type=Path,
        default=None,
        help="Optional PR observation cache file for dry-run testing; rejected with --execute.",
    )
    parser.add_argument("--json", action="store_true", help="Print JSON result.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.execute and args.no_lock:
        parser.error("--execute requires the integration lock; --no-lock is dry-run test-only")
    if args.execute and (
        args.status_file is not None
        or args.config_file is not None
        or args.cache_file is not None
    ):
        parser.error(
            "--execute rejects --status-file/--config-file/--cache-file overrides; live authority comes from the promoted watchdog config"
        )
    if args.execute and (args.skip_smoke or args.smoke_command):
        parser.error(
            "--execute rejects --skip-smoke/--smoke-command overrides; required smoke comes from the promoted live config"
        )
    runner = CommandRunner()
    if args.execute:
        live_config_raw = str(os.environ.get(LIVE_CONFIG_ENV) or "").strip()
        live_config_path = (
            Path(live_config_raw) if live_config_raw else DEFAULT_LIVE_CONFIG
        )
        try:
            status_file, status_root, settings, config_dict = resolve_execute_authority(
                live_config_path, runner, command_root=ROOT
            )
        except (ExecuteAuthorityError, OSError, ValueError) as exc:
            print(
                f"ALERT: auto-integrator live execute authority binding failed: {exc}",
                file=sys.stderr,
            )
            parser.error(f"live execute authority binding failed: {exc}")
    else:
        if args.status_file is not None:
            status_file = args.status_file.resolve()
            status_root = status_file.parent
        else:
            status_root = review_gate.resolve_status_root()
            status_file = status_root / "ai-status.json"
        if args.config_file is not None:
            config_path = args.config_file.resolve()
        else:
            status_config = status_root / ".orchestrator" / "config.json"
            config_path = status_config if status_config.exists() else DEFAULT_CONFIG
        settings = load_settings(config_path, status_root=status_root)
        config_dict = load_json(config_path, {})
        if not isinstance(config_dict, dict):
            config_dict = {}
    if args.max_tasks is not None:
        settings = Settings(**{**settings.__dict__, "max_tasks_per_run": args.max_tasks})
    paths = dict(config_dict.get("paths") or {})
    paths["status_file"] = str(status_file.resolve())
    config_dict["paths"] = paths
    smoke_commands = tuple() if args.skip_smoke else tuple(args.smoke_command) or settings.smoke_commands
    results: list[IntegrationResult] = []
    candidates: list[TaskCandidate] = []
    try:
        with lock_file(settings.lock_path, enabled=not args.no_lock):
            # Candidate selection and repository preflight happen while the same
            # lock that owns merge is held. A contending runner therefore cannot
            # carry stale canonical state across another runner's merge.
            state = load_json(status_file, {})
            discovered_candidates = integration_candidates(
                state,
                config=config_dict,
                task_branch_prefix=settings.task_branch_prefix,
                only_task_id=args.task_id,
                status_root=status_root,
            )
            max_tasks = max(1, int(settings.max_tasks_per_run))
            cache_path: Path | None = None
            if args.execute:
                cache_path = status_root / DEFAULT_PR_CACHE_FILE
            elif args.cache_file is not None:
                cache_path = args.cache_file.resolve()
            observation_cache = (
                PrObservationCache(cache_path) if cache_path is not None else None
            )
            # The review gate reads canonical state from the same root that supplied
            # the candidates, so status file and audit can never disagree by binding.
            gate = ReviewGate(status_root=status_root, state=state)
            actionable_count = 0
            for candidate in discovered_candidates:
                candidates.append(candidate)
                result = integrate_candidate(
                    candidate,
                    settings,
                    runner,
                    root=candidate.repository_root,
                    status_root=status_root,
                    canonical_state_file=status_file,
                    execute=args.execute,
                    require_dedicated_integration_path=args.execute,
                    open_unblock=not args.no_open_unblock,
                    extra_smoke_commands=smoke_commands,
                    gate=gate,
                    config=config_dict,
                    observation_cache=observation_cache,
                )
                results.append(result)
                if result_consumes_run_capacity(candidate, result):
                    actionable_count += 1
                    if actionable_count >= max_tasks:
                        break
            route_behind_results(
                candidates,
                results,
                settings,
                runner,
                root=status_root,
                execute=args.execute,
                open_unblock=not args.no_open_unblock,
                state=state,
            )
            if observation_cache is not None:
                observation_cache.save()
    except IntegrationLockHeld as exc:
        payload = {
            "dry_run": not args.execute,
            "candidate_count": 0,
            "results": [],
            "skipped": True,
            "reason": "integration_lock_held",
            "detail": str(exc),
        }
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(f"auto-integrator skipped reason=integration_lock_held - {exc}")
        return 0
    except IntegrationLockError as exc:
        payload = {
            "dry_run": not args.execute,
            "candidate_count": 0,
            "results": [],
            "skipped": False,
            "reason": "integration_lock_error",
            "detail": str(exc),
        }
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(
                f"auto-integrator failed reason=integration_lock_error - {exc}",
                file=sys.stderr,
            )
        return 2

    payload = {
        "dry_run": not args.execute,
        "candidate_count": len(candidates),
        "results": [result.as_dict() for result in results],
    }
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"auto-integrator dry_run={not args.execute} candidates={len(candidates)}")
        for result in results:
            suffix = f" PR #{result.pr_number}" if result.pr_number else ""
            print(f"- {result.task_id}: {result.action}{suffix} - {result.detail}")
    if any(result.action == "blocked" for result in results):
        return 2
    if any(result.action == "waiting" for result in results):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
