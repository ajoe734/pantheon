from __future__ import annotations

import ast
import fcntl
import io
import json
from datetime import datetime, timezone
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Mapping, Sequence
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from scripts.git import auto_integrator
from rewrite import task_state_store


class FakeRunner(auto_integrator.CommandRunner):
    def __init__(
        self,
        pr: Mapping[str, Any] | None = None,
        rebase_returncode: int = 0,
        merged_pr: Mapping[str, Any] | None = None,
        merge_base_returncode: int = 0,
        disable_auto_clears_request: bool = True,
        disable_auto_returncode: int = 0,
        auto_merge_read_fails: bool = False,
        merge_lands_synchronously: bool = True,
        landed_merged_at: str = "2026-06-12T01:01:07Z",
        ephemeral_merge_returncode: int = 0,
        commits: Mapping[str, Mapping[str, Any]] | None = None,
        requiredness_nodes: Sequence[Mapping[str, Any]] | None = None,
        requiredness_query_fails: bool = False,
        check_filesystem_paths: bool = False,
        git_toplevel_returncode: int = 0,
        git_toplevel_path: str | None = None,
        git_common_dir_returncode: int = 0,
        git_common_dir_path: str | None = None,
        git_status_returncode: int = 0,
        git_status_output: str = "",
        origin_remote_returncode: int = 0,
        origin_remote_slug: str | None = None,
        git_head: str = "abc123",
        symbolic_ref_returncode: int = 1,
        merge_sha: str = "merge123",
        self_review_error: str = "",
        include_branch_ci: bool = True,
        branch_ci_runs: Sequence[Mapping[str, Any]] | None = None,
        branch_ci_runs_query_error: str = "",
        branch_ci_dispatch_error: str = "",
        branch_ci_runs_total_count: int | None = None,
        branch_ci_runs_paginate: bool = False,
        branch_ci_runs_page_errors: Mapping[int, str] | None = None,
        branch_ci_jobs: Sequence[Mapping[str, Any]] | None = None,
    ) -> None:
        super().__init__()
        self.branch_ci_jobs = [dict(job) for job in branch_ci_jobs or ()]
        self.pr = dict(pr) if pr is not None else None
        self.merged_pr = dict(merged_pr) if merged_pr is not None else None
        self.rebase_returncode = rebase_returncode
        self.merge_base_returncode = merge_base_returncode
        self.disable_auto_clears_request = disable_auto_clears_request
        self.disable_auto_returncode = disable_auto_returncode
        self.auto_merge_read_fails = auto_merge_read_fails
        self.check_filesystem_paths = check_filesystem_paths
        self.git_toplevel_returncode = git_toplevel_returncode
        self.git_toplevel_path = git_toplevel_path
        self.git_common_dir_returncode = git_common_dir_returncode
        self.git_common_dir_path = git_common_dir_path
        self.git_status_returncode = git_status_returncode
        self.git_status_output = git_status_output
        self.origin_remote_returncode = origin_remote_returncode
        self.origin_remote_slug = origin_remote_slug
        self.git_head = git_head
        self.symbolic_ref_returncode = symbolic_ref_returncode
        self.merge_sha = merge_sha
        self.self_review_error = self_review_error
        # SUP-GATED-PR-EXACT-HEAD-QUEUE-MERGE-20260805: outcome of the
        # disposable `git merge origin/dev` test-merge run against a behind
        # gated PR's exact reviewed head. 0 = clean (default); non-zero
        # models a real conflict.
        self.ephemeral_merge_returncode = ephemeral_merge_returncode
        # Models whether the synchronous REST merge endpoint returns
        # merged=true. A false result never creates a queue/auto-merge request.
        self.merge_lands_synchronously = merge_lands_synchronously
        self.landed_merged_at = landed_merged_at
        self.commits = {str(sha): dict(payload) for sha, payload in (commits or {}).items()}
        self.requiredness_nodes = [dict(node) for node in (requiredness_nodes or [])]
        self.requiredness_query_fails = requiredness_query_fails
        self.api_payloads: list[dict[str, Any]] = []
        self.reviews: list[dict[str, Any]] = []
        self.tag_refs: set[str] = set()
        self.tag_payloads: dict[str, dict[str, Any]] = {}
        self.tag_objects: dict[str, dict[str, Any]] = {}
        self.dispatches: list[dict[str, Any]] = []
        self.workflow_runs: list[dict[str, Any]] = []
        self.include_branch_ci = include_branch_ci
        self.branch_ci_runs = (
            [dict(run) for run in branch_ci_runs]
            if branch_ci_runs is not None
            else None
        )
        self.branch_ci_runs_query_error = branch_ci_runs_query_error
        self.branch_ci_dispatch_error = branch_ci_dispatch_error
        self.branch_ci_runs_total_count = branch_ci_runs_total_count
        self.branch_ci_runs_paginate = branch_ci_runs_paginate
        self.branch_ci_runs_page_errors = dict(branch_ci_runs_page_errors or {})
        self.branch_ci_dispatches: list[dict[str, Any]] = []
        self._dispatched_branch_ci_runs: list[dict[str, Any]] = []
        self._next_tag_sha = 200

    def _effective_branch_ci_runs(self) -> list[dict[str, Any]]:
        if self.branch_ci_runs is not None:
            return list(self.branch_ci_runs) + list(self._dispatched_branch_ci_runs)
        if self._dispatched_branch_ci_runs:
            return list(self._dispatched_branch_ci_runs)
        pr = self.pr
        if not isinstance(pr, Mapping):
            return []
        if str(pr.get("baseRefName") or "dev").strip() != "dev":
            return []
        pr_num = pr.get("number")
        head_sha = str(pr.get("headRefOid") or "").strip()
        head_branch = str(pr.get("headRefName") or "").strip()
        rollup = pr.get("statusCheckRollup")
        if not pr_num or not head_sha or not isinstance(rollup, list):
            return []
        summary = auto_integrator.summarize_status_rollup(
            rollup, review_bridge_is_required=False, required_contexts=()
        )
        if summary.state == "red":
            return []
        has_green_full = False
        for item in auto_integrator.latest_check_runs(rollup):
            if not isinstance(item, Mapping):
                continue
            if auto_integrator.check_name(item) not in auto_integrator.FULL_CI_REQUIRED_CONTEXTS:
                continue
            values = {
                auto_integrator.normalize_state(item.get("conclusion")),
                auto_integrator.normalize_state(item.get("state")),
                auto_integrator.normalize_state(item.get("status")),
            }
            if values & auto_integrator.SUCCESS_VALUES:
                has_green_full = True
                break
        if not has_green_full:
            return []
        url_slug = auto_integrator.github_review_bridge.repository_from_pull_request_url(
            str(pr.get("url") or "")
        )
        repo = {"full_name": url_slug or "ajoe734/pantheon"}
        return [
            {
                "id": 456000 + int(pr_num),
                "run_attempt": 1,
                "run_started_at": "2026-06-12T00:46:00Z",
                "path": ".github/workflows/branch-ci.yml",
                "repository": repo,
                "head_repository": repo,
                "pull_requests": [
                    {
                        "number": int(pr_num),
                        "head": {"sha": head_sha, "ref": head_branch},
                        "base": {"ref": "dev"},
                    }
                ],
                "event": "workflow_dispatch",
                "head_sha": head_sha,
                "head_branch": head_branch,
                "display_title": f"Branch CI Gate PR#{pr_num} {head_sha}",
                "status": "completed",
                "conclusion": "success",
                "created_at": "2026-06-12T00:46:00Z",
                "updated_at": "2026-06-12T00:55:00Z",
            }
        ]

    def _synthetic_branch_ci_jobs(self, endpoint: str) -> list[dict[str, Any]]:
        """Proven jobs behind the run synthesized for a green full-CI rollup."""

        if self.branch_ci_runs is not None or not self.include_branch_ci:
            return []
        for run in self._effective_branch_ci_runs():
            if f"/actions/runs/{run['id']}/attempts/1/jobs" not in endpoint:
                continue
            if "pull_requests" not in run:
                return []
            steps = {
                "Pin dispatch merge base": "Validate PR and pin merge base",
                "Smoke acceptance": "Prepare merged PR tree",
                "Test sweep (shard 1)": "Prepare merged PR tree",
                "Service suites": "Require every leg to succeed",
            }
            return [
                {
                    "id": run["id"] * 10 + index,
                    "name": name,
                    "status": "completed",
                    "conclusion": "success",
                    "head_sha": run["head_sha"],
                    "run_id": run["id"],
                    "run_attempt": 1,
                    "steps": [
                        {"name": step, "status": "completed", "conclusion": "success"}
                    ],
                }
                for index, (name, step) in enumerate(steps.items())
            ]
        return []

    def _pr_for_command_state(self, command: Sequence[str]) -> Mapping[str, Any] | None:
        if "--state" not in command:
            return self.pr
        state = command[command.index("--state") + 1]
        return self.merged_pr if state == "merged" else self.pr

    def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path = auto_integrator.ROOT,
        check: bool = True,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ):
        if "/attempts/" in str(args[-1]):
            jobs = self.branch_ci_jobs or self._synthetic_branch_ci_jobs(str(args[-1]))
            if jobs:
                command = [str(arg) for arg in args]
                self.commands.append(command)
                body = {"total_count": len(jobs), "jobs": jobs}
                return completed(command, stdout=json.dumps(body))
        del timeout
        command = [str(arg) for arg in args]
        self.commands.append(command)
        joined = " ".join(command)
        api_payload: dict[str, Any] | None = None
        if "--input" in command:
            input_path = Path(command[command.index("--input") + 1])
            api_payload = json.loads(input_path.read_text(encoding="utf-8"))
            self.api_payloads.append(api_payload)
        if command[:3] == ["gh", "pr", "list"]:
            pr = self._pr_for_command_state(command)
            stdout = "[]" if pr is None else '[{"number": %s}]' % pr["number"]
            return completed(command, stdout=stdout)
        if command[:3] == ["gh", "pr", "view"]:
            if command[-2:] == ["--json", "autoMergeRequest"] and self.auto_merge_read_fails:
                raise auto_integrator.CommandFailure(command, 1, "readback unavailable")
            number = command[3]
            for pr in (self.pr, self.merged_pr):
                if pr is not None and str(pr.get("number")) == number:
                    pr_payload = {
                        "state": "OPEN",
                        "isDraft": False,
                        "autoMergeRequest": None,
                        **dict(pr),
                    }
                    return completed(command, stdout=auto_integrator.json.dumps(pr_payload))
            return completed(command, stdout="{}")
        if command[:3] == ["gh", "api", "graphql"]:
            if self.requiredness_query_fails:
                raise auto_integrator.CommandFailure(command, 1, "GraphQL unavailable")
            payload = {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "statusCheckRollup": {
                                "contexts": {"nodes": self.requiredness_nodes}
                            }
                        }
                    }
                }
            }
            return completed(command, stdout=auto_integrator.json.dumps(payload))
        if (
            command[:2] == ["gh", "api"]
            and len(command) == 3
            and command[2].endswith("/actions/workflows?per_page=100")
        ):
            workflows = [
                {
                    "id": 123,
                    "name": "Canonical Review Gate",
                    "state": "active",
                }
            ]
            if self.include_branch_ci and "execute-plans" not in command[2]:
                workflows.append(
                    {
                        "id": 456,
                        "name": "Branch CI Gate",
                        "state": "active",
                    }
                )
            return completed(
                command,
                stdout=auto_integrator.json.dumps({"workflows": workflows}),
            )
        if (
            command[:2] == ["gh", "api"]
            and "/pulls/" in joined
            and command[-1].endswith("/reviews?per_page=100")
            and "--method" not in command
        ):
            return completed(command, stdout=auto_integrator.json.dumps(self.reviews))
        if (
            command[:4] == ["gh", "api", "--method", "POST"]
            and "/pulls/" in joined
            and "/reviews" in joined
        ):
            assert api_payload is not None
            event = str(api_payload.get("event") or "").upper()
            if self.self_review_error and event in ("APPROVE", "REQUEST_CHANGES"):
                if check:
                    raise auto_integrator.CommandFailure(command, 1, self.self_review_error)
                return completed(command, stderr=self.self_review_error, returncode=1)
            state = (
                "COMMENTED"
                if event == "COMMENT"
                else ("APPROVED" if event == "APPROVE" else "CHANGES_REQUESTED")
            )
            review_obj = {
                "id": 91 + len(self.reviews),
                "state": state,
                "commit_id": api_payload.get("commit_id") or "",
                "body": api_payload.get("body") or "",
            }
            self.reviews.append(review_obj)
            return completed(command, stdout=auto_integrator.json.dumps(review_obj))
        if (
            command[:4] == ["gh", "api", "--method", "PUT"]
            and "/pulls/" in joined
            and "/merge" in joined
        ):
            if self.merge_lands_synchronously and self.pr is not None:
                self.pr = {
                    **self.pr,
                    "state": "MERGED",
                    "mergedAt": self.landed_merged_at,
                    "mergeCommit": {"oid": self.merge_sha},
                }
                payload = {"merged": True, "sha": self.merge_sha, "message": "merged"}
            else:
                payload = {"merged": False, "message": "not directly mergeable"}
            return completed(command, stdout=auto_integrator.json.dumps(payload))
        if (
            command[:2] == ["gh", "api"]
            and len(command) == 3
            and command[2].startswith("repos/")
            and "/commits/" in command[2]
        ):
            head_sha = command[2].rsplit("/commits/", 1)[-1].partition("?")[0]
            return completed(command, stdout=auto_integrator.json.dumps(self.commits.get(head_sha, {})))
        if (
            command[:2] == ["gh", "api"]
            and "git/refs/tags/" in command[-1]
            and "--method" not in command
        ):
            tag_name = command[-1].rsplit("git/refs/tags/", 1)[-1].replace("%2F", "/")
            ref = f"refs/tags/{tag_name}"
            if ref in self.tag_payloads:
                return completed(command, stdout=auto_integrator.json.dumps(self.tag_payloads[ref]))
            if ref in self.tag_refs:
                return completed(command, stdout=auto_integrator.json.dumps({"ref": ref, "object": {"sha": self.git_head, "type": "commit"}}))
            if check:
                raise auto_integrator.CommandFailure(command, 1, "Not Found (HTTP 404)")
            return completed(command, stderr="Not Found (HTTP 404)", returncode=1)
        if (
            command[:2] == ["gh", "api"]
            and "git/tags/" in command[-1]
            and "--method" not in command
        ):
            tag_sha = command[-1].rsplit("git/tags/", 1)[-1]
            if tag_sha in self.tag_objects:
                return completed(command, stdout=auto_integrator.json.dumps(self.tag_objects[tag_sha]))
            if check:
                raise auto_integrator.CommandFailure(command, 1, "Not Found (HTTP 404)")
            return completed(command, stderr="Not Found (HTTP 404)", returncode=1)
        if command[:2] == ["gh", "api"] and "/git/tags" in joined and "POST" in command:
            self._next_tag_sha += 1
            tag_sha = f"{self._next_tag_sha:040x}"
            tag_obj = {
                "sha": tag_sha,
                "tag": api_payload.get("tag") if api_payload else "",
                "message": api_payload.get("message") if api_payload else "",
                "object": {"sha": api_payload.get("object") or self.git_head, "type": "commit"} if api_payload else {"sha": self.git_head, "type": "commit"},
            }
            self.tag_objects[tag_sha] = tag_obj
            return completed(command, stdout=auto_integrator.json.dumps(tag_obj))
        if command[:2] == ["gh", "api"] and "/git/refs" in joined and "POST" in command:
            assert api_payload is not None
            ref = api_payload["ref"]
            self.tag_refs.add(ref)
            self.tag_payloads[ref] = {"ref": ref, "object": {"sha": api_payload["sha"], "type": "tag"}}
            return completed(command, stdout=auto_integrator.json.dumps(self.tag_payloads[ref]))
        if (
            command[:2] == ["gh", "api"]
            and "--method" in command
            and "DELETE" in command
            and "git/refs/tags/" in command[-1]
        ):
            tag_name = command[-1].rsplit("git/refs/tags/", 1)[-1].replace("%2F", "/")
            ref = f"refs/tags/{tag_name}"
            self.tag_refs.discard(ref)
            self.tag_payloads.pop(ref, None)
            return completed(command, stdout="{}")
        if (
            command[:2] == ["gh", "api"]
            and "/actions/workflows/123/runs" in joined
            and "POST" not in command
        ):
            return completed(
                command,
                stdout=auto_integrator.json.dumps({"workflow_runs": self.workflow_runs}),
            )
        if (
            command[:2] == ["gh", "api"]
            and ("/actions/workflows/456/runs" in joined or "/actions/runs?" in joined)
            and "POST" not in command
        ):
            endpoint = command[-1]
            page_match = auto_integrator.re.search(r"[?&]page=(\d+)", endpoint)
            page = int(page_match.group(1)) if page_match else 1
            page_err = self.branch_ci_runs_page_errors.get(page) or self.branch_ci_runs_query_error
            if page_err:
                if check:
                    raise auto_integrator.CommandFailure(command, 1, page_err)
                return completed(command, stderr=page_err, returncode=1)
            effective_runs = self._effective_branch_ci_runs()
            if self.branch_ci_runs_paginate:
                per_page = auto_integrator.github_review_bridge.FULL_CI_RUNS_PER_PAGE
                start = (page - 1) * per_page
                page_runs = effective_runs[start : start + per_page]
            else:
                page_runs = effective_runs
            body: dict[str, Any] = {"workflow_runs": page_runs}
            if self.branch_ci_runs_total_count is not None:
                body["total_count"] = self.branch_ci_runs_total_count
            return completed(
                command,
                stdout=auto_integrator.json.dumps(body),
            )
        if (
            command[:2] == ["gh", "api"]
            and "/actions/workflows/456/dispatches" in joined
            and "POST" in command
        ):
            if self.branch_ci_dispatch_error:
                if check:
                    raise auto_integrator.CommandFailure(
                        command, 1, self.branch_ci_dispatch_error
                    )
                return completed(
                    command, stderr=self.branch_ci_dispatch_error, returncode=1
                )
            if api_payload is not None:
                self.branch_ci_dispatches.append(dict(api_payload))
                inputs = api_payload.get("inputs") or {}
                self._dispatched_branch_ci_runs.append(
                    {
                        "id": 9500 + len(self.branch_ci_dispatches),
                        "event": "workflow_dispatch",
                        "head_sha": inputs.get("expected_head_sha"),
                        "head_branch": api_payload.get("ref"),
                        "display_title": (
                            f"Branch CI Gate PR#{inputs.get('pr_number')} "
                            f"{inputs.get('expected_head_sha')}"
                        ),
                        "status": "queued",
                        "conclusion": None,
                        "created_at": datetime.now(timezone.utc)
                        .isoformat()
                        .replace("+00:00", "Z"),
                    }
                )
            return completed(command)
        if command[:2] == ["gh", "api"] and "/actions/workflows/" in joined and "POST" in command:
            if api_payload is not None:
                self.dispatches.append(dict(api_payload))
                # Dispatched runs sit queued, titled with the head sha.
                self.workflow_runs.append(
                    {
                        "id": 9000 + len(self.dispatches),
                        "status": "queued",
                        "display_title": "Canonical Review Gate "
                        + str(api_payload.get("inputs", {}).get("head_sha")),
                        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    }
                )
            return completed(command)
        if command[:3] == ["git", "fetch", "origin"]:
            return completed(command)
        if command[:3] == ["git", "merge-base", "--is-ancestor"]:
            return completed(command, returncode=self.merge_base_returncode)
        if command[:1] == ["git"] and "merge" in command and "--abort" not in command:
            return completed(command, returncode=self.ephemeral_merge_returncode)
        if command[:1] == ["git"] and "merge" in command and "--abort" in command:
            return completed(command)
        if command[:3] == ["git", "worktree", "add"]:
            return completed(command)
        if command[:3] == ["git", "rev-parse", "--show-toplevel"]:
            if self.git_toplevel_returncode != 0:
                return completed(command, returncode=self.git_toplevel_returncode)
            top = self.git_toplevel_path if self.git_toplevel_path is not None else str(cwd)
            return completed(command, stdout=f"{top}\n")
        if command[:3] == ["git", "rev-parse", "--git-common-dir"]:
            if self.git_common_dir_returncode != 0:
                return completed(command, returncode=self.git_common_dir_returncode)
            common_dir = (
                self.git_common_dir_path
                if self.git_common_dir_path is not None
                else str(Path(cwd) / ".git")
            )
            return completed(command, stdout=f"{common_dir}\n")
        if command[:2] == ["git", "status"]:
            return completed(
                command,
                stdout=self.git_status_output,
                returncode=self.git_status_returncode,
            )
        if command[:3] == ["git", "remote", "get-url"]:
            if self.origin_remote_returncode != 0:
                return completed(command, returncode=self.origin_remote_returncode)
            if self.origin_remote_slug:
                slug = self.origin_remote_slug
            elif "execute-plans" in str(cwd) or "execute_plans" in str(cwd):
                slug = "ajoe734/execute-plans"
            else:
                slug = "ajoe734/pantheon"
            return completed(command, stdout=f"https://github.com/{slug}.git\n")
        if command[:3] == ["git", "rev-parse", "HEAD"]:
            return completed(command, stdout=f"{self.git_head}\n")
        if command[:3] == ["git", "symbolic-ref", "-q"]:
            return completed(command, returncode=self.symbolic_ref_returncode)
        if command[:2] == ["git", "rebase"] and "--abort" not in command:
            return completed(command, returncode=self.rebase_returncode)
        if command[:3] == ["git", "worktree", "remove"]:
            return completed(command)
        if command[:3] == ["gh", "pr", "merge"]:
            if "--disable-auto" in command:
                if self.disable_auto_clears_request and self.pr is not None:
                    self.pr = {**self.pr, "autoMergeRequest": None}
                return completed(command, returncode=self.disable_auto_returncode)
            return completed(command)
        if "scripts/ai_status.py" in joined:
            return completed(command)
        return completed(command)

    def run_shell(
        self,
        command: str,
        *,
        cwd: Path,
        check: bool = True,
        env: Mapping[str, str] | None = None,
    ):
        self.commands.append(["sh", "-lc", command])
        return completed(["sh", "-lc", command])


def completed(
    command: Sequence[str], stdout: str = "", returncode: int = 0, stderr: str = ""
):
    class Result:
        def __init__(self) -> None:
            self.args = list(command)
            self.stdout = stdout
            self.stderr = stderr
            self.returncode = returncode

    return Result()


APPROVED_HEAD = "a" * 40


def green_pr(number: int = 44, *, task_id: str = "ABC-001") -> dict[str, Any]:
    return {
        "number": number,
        "title": "Task PR",
        "url": f"https://github.example/pr/{number}",
        "headRefName": f"task/{task_id}",
        "headRefOid": APPROVED_HEAD,
        "baseRefName": "dev",
        "isDraft": False,
        "autoMergeRequest": None,
        "state": "OPEN",
        "mergeStateStatus": "CLEAN",
        "reviewDecision": "APPROVED",
        "commits": [{"oid": APPROVED_HEAD, "committedDate": "2026-06-12T00:30:00Z"}],
        "statusCheckRollup": [
            {"name": "Commit trailers", "conclusion": "SUCCESS", "status": "COMPLETED"},
            {"name": "Runtime mirror guard", "conclusion": "SUCCESS", "status": "COMPLETED"},
            {"name": "Smoke acceptance", "state": "SUCCESS"},
            {"name": "Service suites", "conclusion": "SUCCESS", "status": "COMPLETED"},
            {"name": "Pantheon canonical review gate", "state": "SUCCESS"},
        ],
    }


def approved_gate(
    task_id: str = "ABC-001",
    pr_number: int = 44,
    *,
    owner: str = "Codex",
    reviewer: str = "Claude",
) -> auto_integrator.ReviewGate:
    """Canonical state where the assigned reviewer approved the exact head.

    The approval carries the PR identity binding `command_approve` records;
    without it the gate refuses the merge, which is the point of the binding.
    """

    return auto_integrator.ReviewGate(
        state={
            "tasks": [
                {
                    "id": task_id,
                    "title": "Ready",
                    "status": "review_approved",
                    "owner": owner,
                    "reviewer": reviewer,
                }
            ]
        },
        events=[
            {
                "ts": "2026-06-12T00:45:00Z",
                "agent": reviewer,
                "type": "review_approved",
                "task_id": task_id,
                "message": "Independent review approved.",
                "review_binding": {
                    "pr": pr_number,
                    "head_sha": APPROVED_HEAD,
                    "head_branch": f"task/{task_id}",
                    "base": "dev",
                },
            }
        ],
    )


def operator_accepted_gate(
    task_id: str = "ABC-001", pr_number: int = 44
) -> auto_integrator.ReviewGate:
    binding = {
        "pr": pr_number,
        "head_sha": APPROVED_HEAD,
        "head_branch": f"task/{task_id}",
        "base": "dev",
    }
    return auto_integrator.ReviewGate(
        state={
            "tasks": [
                {
                    "id": task_id,
                    "title": "Ready",
                    "status": "review_approved",
                    "owner": "Codex",
                    "reviewer": "Claude",
                }
            ]
        },
        events=[
            {
                "ts": "2026-06-12T00:45:00Z",
                "agent": "Human/Ops",
                "type": "operator_accepted",
                "task_id": task_id,
                "message": "Human/Ops accepted this exact head.",
                "review_binding": binding,
                "operator_acceptance": {
                    "repository": "ajoe734/pantheon",
                    **binding,
                    "decision": "operator-accept",
                    "actor": "Human/Ops",
                    "mode": "operator_exact_head",
                    "operator_acceptance_proof_ref": (
                        "refs/tags/pantheon-review/operator-accept/" + APPROVED_HEAD
                    ),
                },
            }
        ],
    )


def merged_pr(number: int = 55, *, task_id: str = "ABC-001") -> dict[str, Any]:
    pr = green_pr(number, task_id=task_id)
    pr["state"] = "MERGED"
    pr["mergeCommit"] = {"oid": "merge123"}
    pr["mergedAt"] = "2026-06-12T01:01:07Z"
    return pr


class CandidateSelectionTests(unittest.TestCase):
    def test_candidates_include_approved_and_permitted_merge_then_review_only(self) -> None:
        state = {
            "tasks": [
                {"id": "ABC-001", "title": "Ready", "status": "review_approved", "owner": "Codex", "reviewer": "Claude"},
                {"id": "ABC-002", "title": "Todo", "status": "todo", "owner": "Codex", "reviewer": "Claude"},
                {"id": "ABC-003", "title": "Missing owner", "status": "review_approved", "reviewer": "Claude"},
                {"id": "ABC-004", "title": "Merge then review", "status": "in_progress", "owner": "Codex", "reviewer": "Codex", "merge_policy": "merge_then_review"},
                {"id": "ABC-005", "title": "Independent review", "status": "in_progress", "owner": "Codex", "reviewer": "Claude", "merge_policy": "merge_then_review"},
                {"id": "ABC-006", "title": "Unknown policy", "status": "in_progress", "owner": "Codex", "reviewer": "Codex", "merge_policy": "merge_when_green"},
                {"id": "ABC-007", "title": "Not active", "status": "todo", "owner": "Codex", "reviewer": "Codex", "merge_policy": "merge_then_review"},
            ]
        }

        candidates = auto_integrator.integration_candidates(state)

        self.assertEqual(
            [candidate.task_id for candidate in candidates],
            ["ABC-001", "ABC-004"],
        )
        self.assertEqual(candidates[0].branch, "task/ABC-001")

    def test_candidate_prefers_dedicated_integration_path_over_local_path(self) -> None:
        state = {
            "tasks": [
                {
                    "id": "ABC-001",
                    "title": "Ready",
                    "status": "review_approved",
                    "owner": "Codex",
                    "reviewer": "Claude",
                }
            ]
        }
        config = {
            "coordination": {
                "repositories": {
                    "pantheon": {
                        "repo": "ajoe734/pantheon",
                        "default_branch": "dev",
                        "local_path": "/worker/source/pantheon",
                        "integration_path": "/integration/pantheon/" + "a" * 40,
                    }
                }
            }
        }

        candidate = auto_integrator.integration_candidates(state, config=config)[0]

        self.assertEqual(
            candidate.repository_root,
            Path("/integration/pantheon/" + "a" * 40),
        )
        self.assertTrue(candidate.dedicated_integration_path)

    def test_stale_first_candidate_does_not_starve_open_second_candidate(self) -> None:
        self._assert_observation_does_not_consume_limit("not_ready")

    def test_pending_first_candidate_does_not_starve_ready_second_candidate(self) -> None:
        self._assert_observation_does_not_consume_limit("waiting")

    def test_blocked_first_candidate_does_not_starve_ready_second_candidate(self) -> None:
        self._assert_observation_does_not_consume_limit("blocked")

    def _assert_observation_does_not_consume_limit(self, first_action: str) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            status_file = root / "ai-status.json"
            config_file = root / "config.json"
            status_file.write_text('{"tasks": []}\n', encoding="utf-8")
            config_file.write_text("{}\n", encoding="utf-8")
            first = auto_integrator.TaskCandidate(
                task_id="STALE-001",
                title="Stale or pending",
                owner="Codex",
                reviewer="Codex",
                branch="task/STALE-001",
                raw_task={
                    "status": "in_progress",
                    "owner": "Codex",
                    "reviewer": "Codex",
                    "merge_policy": "merge_then_review",
                },
            )
            second = auto_integrator.TaskCandidate(
                task_id="READY-002",
                title="Ready",
                owner="Codex",
                reviewer="Claude",
                branch="task/READY-002",
                raw_task={"status": "review_approved"},
            )
            outcomes = [
                auto_integrator.IntegrationResult(first.task_id, first_action, "observe"),
                auto_integrator.IntegrationResult(second.task_id, "would_merge", "ready"),
            ]
            output = io.StringIO()
            with mock.patch.object(
                auto_integrator,
                "integration_candidates",
                return_value=[first, second],
            ), mock.patch.object(
                auto_integrator,
                "integrate_candidate",
                side_effect=outcomes,
            ) as integrate, mock.patch("sys.stdout", output):
                auto_integrator.main(
                    [
                        "--no-lock",
                        "--max-tasks",
                        "1",
                        "--status-file",
                        str(status_file),
                        "--config-file",
                        str(config_file),
                        "--json",
                    ]
                )

            payload = json.loads(output.getvalue())
            self.assertEqual(integrate.call_count, 2)
            self.assertEqual(payload["candidate_count"], 2)
            self.assertEqual(
                [result["task_id"] for result in payload["results"]],
                ["STALE-001", "READY-002"],
            )

    def test_default_discovery_binds_to_canonical_status_root_over_local_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            canonical_root = tmp_path / "coordination-root"
            canonical_root.mkdir()
            canonical_status = canonical_root / "ai-status.json"
            canonical_status.write_text(
                json.dumps(
                    {
                        "tasks": [
                            {
                                "id": "CANONICAL-001",
                                "title": "Canonical task",
                                "status": "review_approved",
                                "owner": "Codex",
                                "reviewer": "Claude",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            canonical_audit = canonical_root / "ai-activity-log.jsonl"
            canonical_audit.write_text(
                json.dumps(
                    {
                        "ts": "2026-06-12T00:45:00Z",
                        "agent": "Claude",
                        "type": "review_approved",
                        "task_id": "CANONICAL-001",
                        "message": "Independent review approved.",
                        "review_binding": {
                            "pr": 101,
                            "head_sha": APPROVED_HEAD,
                            "head_branch": "task/CANONICAL-001",
                            "base": "dev",
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            worktree_root = tmp_path / "worktree"
            worktree_root.mkdir()
            worktree_status = worktree_root / "ai-status.json"
            worktree_status.write_text(
                json.dumps(
                    {
                        "tasks": [
                            {
                                "id": "STALE-001",
                                "title": "Stale local task",
                                "status": "todo",
                                "owner": "Codex",
                                "reviewer": "Claude",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            with mock.patch.dict(os.environ, {"PANTHEON_STATUS_ROOT": str(canonical_root)}):
                with mock.patch.object(auto_integrator, "ROOT", worktree_root):
                    runner = FakeRunner(pr=green_pr(number=101, task_id="CANONICAL-001"))
                    with mock.patch.object(auto_integrator, "CommandRunner", return_value=runner):
                        buf = io.StringIO()
                        with mock.patch("sys.stdout", buf):
                            exit_code = auto_integrator.main(["--json", "--no-lock"])
                        self.assertEqual(exit_code, 0)
                        output = json.loads(buf.getvalue())
                        self.assertEqual(output["candidate_count"], 1)
                        self.assertEqual(output["results"][0]["task_id"], "CANONICAL-001")
                        self.assertEqual(output["results"][0]["action"], "would_merge")

    def test_explicit_status_file_overrides_canonical_status_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            canonical_root = tmp_path / "coordination-root"
            canonical_root.mkdir()
            canonical_status = canonical_root / "ai-status.json"
            canonical_status.write_text(
                json.dumps(
                    {
                        "tasks": [
                            {
                                "id": "CANONICAL-001",
                                "title": "Canonical task",
                                "status": "review_approved",
                                "owner": "Codex",
                                "reviewer": "Claude",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            explicit_dir = tmp_path / "explicit"
            explicit_dir.mkdir()
            explicit_status = explicit_dir / "explicit-status.json"
            explicit_status.write_text(
                json.dumps(
                    {
                        "tasks": [
                            {
                                "id": "EXPLICIT-001",
                                "title": "Explicit test task",
                                "status": "review_approved",
                                "owner": "Codex",
                                "reviewer": "Claude",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            explicit_audit = explicit_dir / "ai-activity-log.jsonl"
            explicit_audit.write_text(
                json.dumps(
                    {
                        "ts": "2026-06-12T00:45:00Z",
                        "agent": "Claude",
                        "type": "review_approved",
                        "task_id": "EXPLICIT-001",
                        "message": "Independent review approved.",
                        "review_binding": {
                            "pr": 102,
                            "head_sha": APPROVED_HEAD,
                            "head_branch": "task/EXPLICIT-001",
                            "base": "dev",
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            with mock.patch.dict(os.environ, {"PANTHEON_STATUS_ROOT": str(canonical_root)}):
                runner = FakeRunner(pr=green_pr(number=102, task_id="EXPLICIT-001"))
                with mock.patch.object(auto_integrator, "CommandRunner", return_value=runner):
                    buf = io.StringIO()
                    with mock.patch("sys.stdout", buf):
                        exit_code = auto_integrator.main(
                            ["--status-file", str(explicit_status), "--json", "--no-lock"]
                        )
                    self.assertEqual(exit_code, 0)
                    output = json.loads(buf.getvalue())
                    self.assertEqual(output["candidate_count"], 1)
                    self.assertEqual(output["results"][0]["task_id"], "EXPLICIT-001")
                    self.assertEqual(output["results"][0]["action"], "would_merge")

    def test_stale_local_worktree_status_without_canonical_root_has_no_candidates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            worktree_root = tmp_path / "worktree"
            worktree_root.mkdir()
            worktree_status = worktree_root / "ai-status.json"
            worktree_status.write_text(
                json.dumps(
                    {
                        "tasks": [
                            {
                                "id": "LOCAL-001",
                                "title": "Local task",
                                "status": "todo",
                                "owner": "Codex",
                                "reviewer": "Claude",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            env = dict(os.environ)
            env.pop("PANTHEON_STATUS_ROOT", None)
            with mock.patch.dict(os.environ, env, clear=True):
                with mock.patch.object(auto_integrator, "ROOT", worktree_root):
                    runner = FakeRunner(pr=green_pr(number=103))
                    with mock.patch.object(auto_integrator, "CommandRunner", return_value=runner):
                        buf = io.StringIO()
                        with mock.patch("sys.stdout", buf):
                            exit_code = auto_integrator.main(["--json", "--no-lock"])
                        self.assertEqual(exit_code, 0)
                        output = json.loads(buf.getvalue())
                        self.assertEqual(output["candidate_count"], 0)


class CheckSummaryTests(unittest.TestCase):
    def test_green_rollup(self) -> None:
        summary = auto_integrator.summarize_status_rollup(
            [
                {"name": "trailers", "conclusion": "SUCCESS", "status": "COMPLETED"},
                {"context": "smoke", "state": "SUCCESS"},
            ]
        )

        self.assertEqual(summary.state, "green")
        self.assertEqual(summary.total, 2)

    def test_pending_rollup(self) -> None:
        summary = auto_integrator.summarize_status_rollup(
            [{"name": "ci", "status": "IN_PROGRESS"}]
        )

        self.assertEqual(summary.state, "pending")
        self.assertEqual(summary.pending, ("ci",))

    def test_red_rollup(self) -> None:
        summary = auto_integrator.summarize_status_rollup(
            [{"name": "ci", "conclusion": "FAILURE"}]
        )

        self.assertEqual(summary.state, "red")
        self.assertEqual(summary.failing, ("ci",))


class GitHubJsonCommandRunnerTests(unittest.TestCase):
    def test_post_payload_is_available_to_gh_and_removed_afterward(self) -> None:
        runner = FakeRunner()
        client = auto_integrator.GitHubJsonCommandRunner(runner, root=REPO_ROOT)

        result = client.run_json(
            ["gh", "api", "--method", "POST", "repos/example/repo/example", "--input", "-"],
            payload={"hello": "world"},
        )

        self.assertIsNone(result)
        self.assertEqual(runner.api_payloads, [{"hello": "world"}])
        command = runner.commands[-1]
        self.assertNotEqual(command[-1], "-")
        self.assertFalse(Path(command[-1]).exists())


class IntegrationPlanTests(unittest.TestCase):

    def test_validate_pr_literal_reasons_are_the_shared_canonical_registry_values(self) -> None:
        tree = ast.parse(
            Path(auto_integrator.__file__).read_text(encoding="utf-8")
        )
        function = next(
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "validate_pr"
        )
        literal_reasons = {
            node.value.value
            for node in ast.walk(function)
            if isinstance(node, ast.Return)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        }

        self.assertEqual(
            literal_reasons,
            {
                "pr-is-draft",
                "head-branch-mismatch",
                "base-branch-mismatch",
                "repository-mismatch",
            },
        )
        self.assertLessEqual(literal_reasons, auto_integrator.unblock_contract.REASONS)

    def test_validate_pr_blockers_publish_canonical_durable_unblock_requests(self) -> None:
        cases = {
            "pr-is-draft": {"isDraft": True},
            "head-branch-mismatch": {"headRefName": "task/WRONG-001"},
            "base-branch-mismatch": {"baseRefName": "main"},
            "repository-mismatch": {
                "url": "https://github.com/ajoe734/execute-plans/pull/44"
            },
        }
        for reason, changes in cases.items():
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as tmp_dir:
                status_root = Path(tmp_dir)
                candidate = auto_integrator.TaskCandidate(
                    task_id="ABC-001",
                    title="Ready",
                    owner="Codex",
                    reviewer="Claude",
                    branch="task/ABC-001",
                    raw_task={
                        "generation": 7,
                        "delivery_binding": {"pr": 44, "head_sha": APPROVED_HEAD},
                    },
                )
                pr = green_pr()
                pr.update(changes)

                result = auto_integrator.integrate_candidate(
                    candidate,
                    auto_integrator.Settings(
                        status_identity_sha256="d" * 64,
                        command_runtime_sha="b" * 40,
                    ),
                    FakeRunner(pr=pr),
                    status_root=status_root,
                    execute=True,
                    gate=approved_gate(),
                )

                expected_id = auto_integrator.unblock_task_id(candidate, reason)
                self.assertEqual(result.action, "blocked")
                self.assertEqual(result.unblock_task_id, expected_id)
                requests = list(
                    (status_root / auto_integrator.UNBLOCK_REQUEST_INBOX).glob("*.json")
                )
                self.assertEqual(len(requests), 1)
                request = json.loads(requests[0].read_text(encoding="utf-8"))
                self.assertEqual(request["reason"], reason)
                self.assertEqual(request["unblock_task_id"], expected_id)

    def test_merge_owner_contract_is_task_dev_not_release_promotion(self) -> None:
        contract = (REPO_ROOT / "scripts/git/auto_integrator_contract.md").read_text(
            encoding="utf-8"
        )
        release_runner = (REPO_ROOT / "scripts/git/publish_promote.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("canonical `task/* -> dev` integration", contract)
        self.assertIn("separate release authority", contract)
        self.assertIn("def request_verified_auto_merge", release_runner)
        self.assertIn('["gh", "pr", "merge", promote_branch, "--auto", "--merge"]', release_runner)

    def test_execute_cannot_bypass_integration_lock(self) -> None:
        with self.assertRaises(SystemExit) as raised:
            auto_integrator.main(["--execute", "--no-lock"])
        self.assertEqual(raised.exception.code, 2)

    def test_execute_cannot_override_promoted_smoke_policy(self) -> None:
        for override in (["--skip-smoke"], ["--smoke-command", "true"]):
            with self.subTest(override=override), self.assertRaises(SystemExit) as raised:
                auto_integrator.main(["--execute", *override])
            self.assertEqual(raised.exception.code, 2)

    def test_execute_authority_binds_watchdog_runtime_status_and_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            head = "b" * 40
            command_root = root / "command-runtimes" / head
            command_root.mkdir(parents=True)
            status_root = root / "status"
            (status_root / ".orchestrator").mkdir(parents=True)
            status_file = status_root / "ai-status.json"
            status_file.write_text('{"tasks": []}\n', encoding="utf-8")
            live_config = root / "runtime" / "live.json"
            live_config.parent.mkdir()
            payload = {
                "paths": {"status_file": str(status_file)},
                "review_gate": {"github_review_bridge_required": False},
                "watchdog": {
                    "supervisor_command": [
                        sys.executable,
                        str(command_root / ".orchestrator" / "supervisor.py"),
                        "--config",
                        str(live_config),
                    ]
                },
                "branch_workflow": {
                    "task_pr": {
                        "required_status_checks": [
                            "Commit trailers",
                            "Runtime mirror guard",
                            "Smoke acceptance",
                        ]
                    },
                    "auto_integrator": {
                        "lock_file": ".orchestrator/auto-integrator.lock"
                    },
                },
            }
            live_config.write_text(json.dumps(payload), encoding="utf-8")
            runner = FakeRunner(git_head=head)

            resolved = auto_integrator.resolve_execute_authority(
                live_config, runner, command_root=command_root
            )
            self.assertEqual(resolved[0], status_file)
            self.assertEqual(
                resolved[2].lock_path.resolve(),
                (status_root / auto_integrator.DEFAULT_LOCK).resolve(),
            )
            self.assertEqual(resolved[2].command_runtime_sha, head)

            forged = json.loads(json.dumps(payload))
            forged["branch_workflow"]["auto_integrator"]["lock_file"] = str(
                root / "private.lock"
            )
            live_config.write_text(json.dumps(forged), encoding="utf-8")
            with self.assertRaisesRegex(
                auto_integrator.ExecuteAuthorityError, "lock must be canonical"
            ):
                auto_integrator.resolve_execute_authority(
                    live_config, runner, command_root=command_root
                )

    def test_execute_authority_rejects_empty_absent_and_malformed_review_bridge_policy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            head = "b" * 40
            command_root = root / "command-runtimes" / head
            command_root.mkdir(parents=True)
            status_root = root / "status"
            (status_root / ".orchestrator").mkdir(parents=True)
            status_file = status_root / "ai-status.json"
            status_file.write_text('{"tasks": []}\n', encoding="utf-8")
            live_config = root / "runtime" / "live.json"
            live_config.parent.mkdir()
            runner = FakeRunner(git_head=head)

            # Completely empty payload
            live_config.write_text(json.dumps({}), encoding="utf-8")
            with self.assertRaisesRegex(
                auto_integrator.ExecuteAuthorityError, "live config watchdog.supervisor_command is missing"
            ):
                auto_integrator.resolve_execute_authority(
                    live_config, runner, command_root=command_root
                )

            valid_base = {
                "paths": {"status_file": str(status_file)},
                "watchdog": {
                    "supervisor_command": [
                        sys.executable,
                        str(command_root / ".orchestrator" / "supervisor.py"),
                        "--config",
                        str(live_config),
                    ]
                },
                "branch_workflow": {
                    "task_pr": {
                        "required_status_checks": [
                            "Commit trailers",
                            "Runtime mirror guard",
                            "Smoke acceptance",
                        ]
                    },
                    "auto_integrator": {
                        "lock_file": ".orchestrator/auto-integrator.lock"
                    },
                },
            }

            # Missing review_gate section
            live_config.write_text(json.dumps(valid_base), encoding="utf-8")
            with self.assertRaisesRegex(
                auto_integrator.ExecuteAuthorityError, "invalid review bridge policy: review_gate configuration is required"
            ):
                auto_integrator.resolve_execute_authority(
                    live_config, runner, command_root=command_root
                )

            # Malformed review_gate section
            malformed_gate = json.loads(json.dumps(valid_base))
            malformed_gate["review_gate"] = "invalid"
            live_config.write_text(json.dumps(malformed_gate), encoding="utf-8")
            with self.assertRaisesRegex(
                auto_integrator.ExecuteAuthorityError, "invalid review bridge policy: review_gate configuration is required and must be a mapping"
            ):
                auto_integrator.resolve_execute_authority(
                    live_config, runner, command_root=command_root
                )

            # Missing branch_workflow section
            missing_bw = {
                "paths": {"status_file": str(status_file)},
                "watchdog": valid_base["watchdog"],
                "review_gate": {"github_review_bridge_required": False},
            }
            live_config.write_text(json.dumps(missing_bw), encoding="utf-8")
            with self.assertRaisesRegex(
                auto_integrator.ExecuteAuthorityError, "invalid review bridge policy: branch_workflow configuration is required"
            ):
                auto_integrator.resolve_execute_authority(
                    live_config, runner, command_root=command_root
                )

    def test_execute_authority_rejects_command_root_differing_from_promoted_watchdog_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            head1 = "a" * 40
            head2 = "b" * 40
            command_root = root / "command-runtimes" / head1
            command_root.mkdir(parents=True)
            watchdog_root = root / "command-runtimes" / head2
            watchdog_root.mkdir(parents=True)
            status_root = root / "status"
            (status_root / ".orchestrator").mkdir(parents=True)
            status_file = status_root / "ai-status.json"
            status_file.write_text('{"tasks": []}\n', encoding="utf-8")
            live_config = root / "runtime" / "live.json"
            live_config.parent.mkdir()
            payload = {
                "paths": {"status_file": str(status_file)},
                "review_gate": {"github_review_bridge_required": False},
                "watchdog": {
                    "supervisor_command": [
                        sys.executable,
                        str(watchdog_root / ".orchestrator" / "supervisor.py"),
                        "--config",
                        str(live_config),
                    ]
                },
                "branch_workflow": {
                    "task_pr": {
                        "required_status_checks": ["Commit trailers"]
                    },
                    "auto_integrator": {
                        "lock_file": ".orchestrator/auto-integrator.lock"
                    },
                },
            }
            live_config.write_text(json.dumps(payload), encoding="utf-8")
            runner = FakeRunner(git_head=head1)

            with self.assertRaisesRegex(
                auto_integrator.ExecuteAuthorityError,
                "auto-integrator command root is not the promoted watchdog root",
            ):
                auto_integrator.resolve_execute_authority(
                    live_config, runner, command_root=command_root
                )

    def test_main_execute_authority_binding_failure_emits_alert_to_stderr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            missing_config = root / "nonexistent-live.json"
            stderr_buf = io.StringIO()
            with mock.patch.dict(os.environ, {auto_integrator.LIVE_CONFIG_ENV: str(missing_config)}):
                with mock.patch("sys.stderr", stderr_buf):
                    with self.assertRaises(SystemExit) as cm:
                        auto_integrator.main(["--execute"])
                    self.assertEqual(cm.exception.code, 2)
            self.assertIn("ALERT: auto-integrator live execute authority binding failed", stderr_buf.getvalue())

    def test_integration_candidates_recognizes_configured_integration_path_for_pantheon(self) -> None:
        state = {
            "tasks": [
                {
                    "id": "OPS-001",
                    "title": "Ready",
                    "status": "review_approved",
                    "owner": "Antigravity",
                    "reviewer": "Codex2",
                }
            ]
        }
        config = {
            "coordination": {
                "repositories": {
                    "pantheon": {
                        "repo": "ajoe734/pantheon",
                        "integration_path": "/home/pantheon-ci-deploy/integration-runtimes/pantheon/" + "f" * 40,
                    }
                }
            }
        }
        candidates = auto_integrator.integration_candidates(state, config=config)
        self.assertEqual(len(candidates), 1)
        self.assertTrue(candidates[0].dedicated_integration_path)
        self.assertEqual(
            candidates[0].repository_root,
            Path("/home/pantheon-ci-deploy/integration-runtimes/pantheon/" + "f" * 40),
        )

    def test_live_execute_requires_explicit_dedicated_integration_path(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
            repository_root=Path("/worker/source/pantheon"),
            dedicated_integration_path=False,
        )
        runner = FakeRunner(pr=green_pr())

        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=True,
            require_dedicated_integration_path=True,
            open_unblock=False,
            gate=approved_gate(),
        )

        self.assertEqual(result.action, "blocked")
        self.assertIn("no explicit integration_path", result.detail)
        self.assertEqual(runner.commands, [])

    def test_execute_preflight_rejects_linked_worktree_common_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            source = root / "source"
            source.mkdir()
            subprocess.run(["git", "init", "-b", "dev"], cwd=source, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=source, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=source, check=True)
            (source / "README").write_text("test\n", encoding="utf-8")
            subprocess.run(["git", "add", "README"], cwd=source, check=True)
            subprocess.run(["git", "commit", "-m", "test"], cwd=source, check=True, capture_output=True)
            head = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=source, check=True, capture_output=True, text=True
            ).stdout.strip()
            linked = root / head
            subprocess.run(
                ["git", "worktree", "add", "--detach", str(linked), head],
                cwd=source,
                check=True,
                capture_output=True,
            )
            candidate = auto_integrator.TaskCandidate(
                "ABC-001", "Ready", "Codex", "Claude", "task/ABC-001",
                repository_root=linked,
                dedicated_integration_path=True,
            )

            problem = auto_integrator.preflight_repository(
                candidate,
                auto_integrator.CommandRunner(),
                linked,
                require_standalone_integration=True,
            )
            self.assertEqual(problem[0], "integration-checkout-not-standalone")

    def test_execute_preflight_accepts_two_standalone_versioned_clones(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            for repository_id, slug in (
                ("pantheon", "ajoe734/pantheon"),
                ("execute_plans", "ajoe734/execute-plans"),
            ):
                source = root / f"{repository_id}-source"
                source.mkdir()
                subprocess.run(["git", "init", "-b", "dev"], cwd=source, check=True, capture_output=True)
                subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=source, check=True)
                subprocess.run(["git", "config", "user.name", "Test"], cwd=source, check=True)
                (source / "README").write_text(repository_id + "\n", encoding="utf-8")
                subprocess.run(["git", "add", "README"], cwd=source, check=True)
                subprocess.run(["git", "commit", "-m", "test"], cwd=source, check=True, capture_output=True)
                head = subprocess.run(
                    ["git", "rev-parse", "HEAD"], cwd=source, check=True, capture_output=True, text=True
                ).stdout.strip()
                destination_parent = root / f"{repository_id}-integration"
                destination_parent.mkdir()
                destination = destination_parent / head
                subprocess.run(
                    ["git", "clone", "--no-local", str(source), str(destination)],
                    check=True,
                    capture_output=True,
                )
                subprocess.run(["git", "checkout", "--detach", head], cwd=destination, check=True, capture_output=True)
                candidate = auto_integrator.TaskCandidate(
                    repository_id + "-TASK", "Ready", "Codex", "Claude", "task/TASK",
                    repository_id=repository_id,
                    repository_slug=slug,
                    repository_root=destination,
                    dedicated_integration_path=True,
                )
                self.assertIsNone(
                    auto_integrator.preflight_repository(
                        candidate,
                        auto_integrator.CommandRunner(),
                        destination,
                        require_standalone_integration=True,
                    )
                )

    def test_main_execute_rejects_cli_status_and_config_authority_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            status_file = root / "ai-status.json"
            config_file = root / "config.json"
            with self.assertRaises(SystemExit) as raised:
                auto_integrator.main(
                    [
                        "--execute",
                        "--status-file",
                        str(status_file),
                        "--config-file",
                        str(config_file),
                    ]
                )
            self.assertEqual(raised.exception.code, 2)

    def test_merge_then_review_open_pr_flows_through_locked_runner_to_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            coordination_root = root / "coordination"
            repository_root = root / APPROVED_HEAD
            coordination_root.mkdir()
            subprocess.run(
                ["git", "init", "-b", "dev", str(repository_root)],
                check=True,
                capture_output=True,
            )
            status_file = coordination_root / "ai-status.json"
            config_file = coordination_root / "config.json"
            lock_path = coordination_root / "auto-integrator.lock"
            status_file.write_text(
                json.dumps(
                    {
                        "tasks": [
                            {
                                "id": "ABC-001",
                                "title": "Ready to integrate",
                                "status": "in_progress",
                                "owner": "Codex",
                                "reviewer": "Codex",
                                "merge_policy": "merge_then_review",
                            }
                        ]
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            config_file.write_text(
                json.dumps(
                    {
                        "paths": {"status_file": str(status_file)},
                        "review_gate": {"github_review_bridge_required": False},
                        "coordination": {
                            "repositories": {
                                "pantheon": {
                                    "local_path": str(repository_root),
                                    "integration_path": str(repository_root),
                                }
                            }
                        },
                        "branch_workflow": {
                            "task_pr": {
                                "required_status_checks": [
                                    "Commit trailers",
                                    "Runtime mirror guard",
                                    "Smoke acceptance",
                                ]
                            },
                            "auto_integrator": {
                                "lock_file": str(lock_path),
                                "max_tasks_per_run": 1,
                            },
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            runner = FakeRunner(
                pr=green_pr(),
                check_filesystem_paths=True,
                git_head=APPROVED_HEAD,
            )
            output = io.StringIO()

            with mock.patch.object(
                auto_integrator, "CommandRunner", return_value=runner
            ), mock.patch.object(
                auto_integrator,
                "resolve_execute_authority",
                return_value=(
                    status_file,
                    coordination_root,
                    auto_integrator.Settings(
                        lock_path=lock_path,
                        max_tasks_per_run=1,
                        smoke_commands=("true",),
                    ),
                    json.loads(config_file.read_text(encoding="utf-8")),
                ),
            ), mock.patch("sys.stdout", output):
                returncode = auto_integrator.main(
                    [
                        "--execute",
                        "--json",
                    ]
                )

            payload = json.loads(output.getvalue())
            self.assertEqual(returncode, 0)
            self.assertEqual(payload["candidate_count"], 1)
            self.assertEqual(payload["results"][0]["action"], "merged")
            self.assertIn(
                "left ABC-001 at canonical status in_progress for post-merge review/finalization",
                payload["results"][0]["detail"],
            )
            self.assertIn(
                [
                    "gh",
                    "api",
                    "--method",
                    "PUT",
                    "repos/ajoe734/pantheon/pulls/44/merge",
                    "-f",
                    f"sha={APPROVED_HEAD}",
                    "-f",
                    "merge_method=merge",
                ],
                runner.commands,
            )
            self.assertIn(["sh", "-lc", "true"], runner.commands)
            self.assertFalse(
                any(
                    command[:3] == ["gh", "pr", "merge"] and "--auto" in command
                    for command in runner.commands
                )
            )
            self.assertEqual(
                json.loads(lock_path.read_text(encoding="utf-8"))["state"],
                "released",
            )

    def test_merge_command_uses_synchronous_exact_head_rest_endpoint(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        command = auto_integrator.merge_command(
            candidate, 44, exact_head=APPROVED_HEAD
        )
        self.assertEqual(
            command,
            [
                "gh",
                "api",
                "--method",
                "PUT",
                "repos/ajoe734/pantheon/pulls/44/merge",
                "-f",
                f"sha={APPROVED_HEAD}",
                "-f",
                "merge_method=merge",
            ],
        )

    def test_non_merge_method_is_rejected_at_config_load(self) -> None:
        with mock.patch.object(
            auto_integrator,
            "load_json",
            return_value={
                "branch_workflow": {"auto_integrator": {"merge_method": "squash"}}
            },
        ):
            with self.assertRaisesRegex(ValueError, "requires merge commits"):
                auto_integrator.load_settings()


    def test_task_brief_only_successor_is_rejected_without_a_fresh_review(self) -> None:
        """OPS-LEGACY-REVIEW-RETIRE-001: the generated-brief carry-forward
        exception is retired. A direct successor that changes only
        .orchestrator/task-briefs/ paths after the approved head is just an
        unreviewed head now -- it must block integration exactly like any
        other unapproved successor, and the integrator must never classify
        it, tag it, or dispatch a workflow for it.
        """

        successor = "b" * 40
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        pr = green_pr()
        pr.update(
            {
                "url": "https://github.com/ajoe734/pantheon/pull/44",
                "headRefOid": successor,
                "commits": [{"oid": successor, "committedDate": "2026-06-12T00:50:00Z"}],
            }
        )
        runner = FakeRunner(
            pr=pr,
            commits={
                successor: {
                    "sha": successor,
                    "parents": [{"sha": APPROVED_HEAD}],
                    "files": [
                        {
                            "filename": ".orchestrator/task-briefs/abc_001.md",
                            "status": "modified",
                        }
                    ],
                }
            },
        )

        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(smoke_commands=("true",)),
            runner,
            execute=True,
            open_unblock=False,
            gate=approved_gate(),
        )

        self.assertEqual(result.action, "blocked")
        self.assertIn("approval_head_mismatch", result.detail)
        # No carry-forward classification, tag, or workflow dispatch ever runs.
        self.assertFalse(
            any(
                command[:2] == ["gh", "api"]
                and command[-1].startswith(f"repos/ajoe734/pantheon/commits/{successor}?")
                for command in runner.commands
            )
        )
        self.assertFalse(any("/git/tags" in " ".join(command) for command in runner.commands))
        self.assertFalse(any("/actions/workflows/" in " ".join(command) for command in runner.commands))
        self.assertFalse(any(command[:3] == ["gh", "pr", "merge"] for command in runner.commands))

    def test_rejected_gate_never_touches_the_retired_carry_forward_machinery(self) -> None:
        successor = "b" * 40
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        pr = green_pr()
        pr.update(
            {
                "url": "https://github.com/ajoe734/pantheon/pull/44",
                "headRefOid": successor,
                "commits": [{"oid": successor, "committedDate": "2026-06-12T00:50:00Z"}],
            }
        )
        runner = FakeRunner(
            pr=pr,
            commits={
                successor: {
                    "sha": successor,
                    "parents": [{"sha": APPROVED_HEAD}],
                    "files": [{"filename": ".orchestrator/task-briefs/abc_001.md"}],
                }
            },
        )
        rejected_gate = auto_integrator.ReviewGate(
            state={
                "tasks": [
                    {
                        "id": "ABC-001",
                        "title": "Ready",
                        "status": "review",
                        "owner": "Codex",
                        "reviewer": "Claude",
                    }
                ]
            },
            events=approved_gate().events,
        )

        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(smoke_commands=("true",)),
            runner,
            execute=True,
            open_unblock=False,
            gate=rejected_gate,
        )

        self.assertEqual(result.action, "blocked")
        self.assertIn("review_not_approved", result.detail)
        self.assertFalse(any("/git/tags" in " ".join(command) for command in runner.commands))
        self.assertFalse(any("/git/refs" in " ".join(command) for command in runner.commands))
        self.assertFalse(any("/actions/workflows/" in " ".join(command) for command in runner.commands))
        self.assertFalse(any(command[:3] == ["gh", "pr", "merge"] for command in runner.commands))

    def test_dry_run_would_merge_green_clean_pr(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        runner = FakeRunner(pr=green_pr())

        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(smoke_commands=("true",)),
            runner,
            execute=False,
            gate=approved_gate(),
        )

        self.assertEqual(result.action, "would_merge")
        self.assertTrue(result.dry_run)
        self.assertIn(["sh", "-lc", "true"], runner.commands)
        self.assertFalse(any(command[:3] == ["gh", "pr", "merge"] for command in runner.commands))

    def test_dry_run_reports_operator_acceptance_without_calling_it_reviewer_approval(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(smoke_commands=("true",)),
            FakeRunner(pr=green_pr()),
            execute=False,
            gate=operator_accepted_gate(),
        )

        self.assertEqual(result.action, "would_merge")
        self.assertIn("accepted by Human/Ops", result.detail)
        self.assertNotIn("approved by Claude", result.detail)

    def test_authority_failure_does_not_publish_recursive_repair(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            candidate = auto_integrator.TaskCandidate(
                task_id="INTEGRATION-UNBLOCK-ABC", title="Repair", owner="Codex", reviewer="Claude",
                branch="task/INTEGRATION-UNBLOCK-ABC",
                raw_task={"generation": 2, "delivery_binding": {"pr": 44, "head_sha": APPROVED_HEAD}},
            )
            for reason in ("review-gate-approval-revoked", "final-review-gate-changed", "canonical-state-refresh-failed"):
                self.assertIsNone(auto_integrator.open_unblock_task(
                    candidate, reason, "canonical authority needs resolution",
                    auto_integrator.Settings(), FakeRunner(), root=root, execute=True))
            self.assertFalse((root / auto_integrator.UNBLOCK_REQUEST_INBOX).exists())

    def test_repair_tasks_never_spawn_children_for_any_reason(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            for task_id, provenance in (
                ("INTEGRATION-UNBLOCK-ABC", {}),
                ("renamed-repair", {"unblock_request": {"source_task_id": "ABC"}}),
                ("legacy-repair", {"auto_created_by": "auto_integrator"}),
                ("current-repair", {"auto_created_by": "supervisor:auto_integrator_unblock_request"}),
            ):
                candidate = auto_integrator.TaskCandidate(
                    task_id=task_id, title="Repair", owner="Codex", reviewer="Claude",
                    branch=f"task/{task_id}", raw_task=provenance | {
                        "generation": 2, "delivery_binding": {"pr": 44, "head_sha": APPROVED_HEAD},
                    },
                )
                for reason in auto_integrator.unblock_contract.REASONS:
                    for execute in (False, True):
                        with self.subTest(task_id=task_id, reason=reason, execute=execute):
                            self.assertIsNone(auto_integrator.open_unblock_task(
                                candidate, reason, "still blocked", auto_integrator.Settings(),
                                FakeRunner(), root=root, execute=execute))
            self.assertFalse((root / auto_integrator.UNBLOCK_REQUEST_INBOX).exists())

    def test_red_checks_open_unblock_in_execute_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir, mock.patch.dict(
            os.environ, {}, clear=True
        ):
            status_root = Path(tmp_dir)
            candidate = auto_integrator.TaskCandidate(
                task_id="ABC-001",
                title="Ready",
                owner="Codex",
                reviewer="Claude",
                branch="task/ABC-001",
                raw_task={
                    "generation": 7,
                    "delivery_binding": {"pr": 44, "head_sha": APPROVED_HEAD},
                },
            )
            pr = green_pr()
            pr["statusCheckRollup"] = [{"name": "ci", "conclusion": "FAILURE"}]
            runner = FakeRunner(pr=pr)

            result = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(
                    status_identity_sha256="d" * 64,
                    command_runtime_sha="b" * 40,
                ),
                runner,
                status_root=status_root,
                execute=True,
                gate=approved_gate(),
            )

            self.assertEqual(result.action, "blocked")
            self.assertEqual(
                result.unblock_task_id,
                auto_integrator.unblock_task_id(candidate, "ci-red"),
            )
            requests = list((status_root / auto_integrator.UNBLOCK_REQUEST_INBOX).glob("*.json"))
            self.assertEqual(len(requests), 1)
            request = json.loads(requests[0].read_text(encoding="utf-8"))
            self.assertEqual(request["command_runtime_sha"], "b" * 40)
            self.assertEqual(request["pr"], 44)
            self.assertEqual(request["head_sha"], APPROVED_HEAD)
            self.assertEqual(request["source_task_generation"], 7)
            self.assertFalse(any("scripts/ai_status.py" in " ".join(command) for command in runner.commands))
            self.assertFalse(any(command[:3] == ["gh", "pr", "merge"] for command in runner.commands))

            auto_integrator.open_unblock_task(
                candidate,
                "ci-red",
                result.detail,
                auto_integrator.Settings(
                    status_identity_sha256="d" * 64,
                    command_runtime_sha="b" * 40,
                ),
                runner,
                root=status_root,
                execute=True,
            )
            self.assertEqual(len(list((status_root / auto_integrator.UNBLOCK_REQUEST_INBOX).glob("*.json"))), 1)

    def test_merge_then_review_exact_head_conflict_opens_unblock_without_merge(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        runner = FakeRunner(
            pr=green_pr(),
            merge_base_returncode=1,
            ephemeral_merge_returncode=1,
        )

        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=True,
            gate=auto_integrator.ReviewGate(
                state={
                    "tasks": [
                        {
                            "id": "ABC-001",
                            "title": "Ready",
                            "status": "in_progress",
                            "owner": "Codex",
                            "reviewer": "Codex",
                            "merge_policy": "merge_then_review",
                        }
                    ]
                },
                events=[],
            ),
        )

        self.assertEqual(result.action, "blocked")
        self.assertIsNone(result.unblock_task_id)
        self.assertFalse(any(command[:3] == ["gh", "pr", "merge"] for command in runner.commands))

    def test_unblock_request_write_failure_does_not_abort_candidate_result(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
            raw_task={
                "generation": 1,
                "delivery_binding": {"pr": 44, "head_sha": APPROVED_HEAD},
            },
        )
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(auto_integrator, "_write_unblock_request", side_effect=OSError("disk full")),
        ):
            result = auto_integrator.open_unblock_task(
                candidate,
                "ci-red",
                "CI failed",
                auto_integrator.Settings(
                    status_identity_sha256="d" * 64,
                    command_runtime_sha="b" * 40,
                ),
                FakeRunner(),
                root=REPO_ROOT,
                execute=True,
            )

        self.assertIsNone(result)

    def test_unknown_unblock_reason_is_rejected_without_writing_inbox(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            candidate = auto_integrator.TaskCandidate(
                task_id="ABC-001", title="Ready", owner="Codex", reviewer="Claude",
                branch="task/ABC-001", repository_slug="ajoe734/pantheon",
                raw_task={
                    "generation": 7,
                    "delivery_binding": {"pr": 44, "head_sha": APPROVED_HEAD},
                },
            )

            result = auto_integrator.open_unblock_task(
                candidate, "producer-invented-reason", "not in the finite contract",
                auto_integrator.Settings(
                    status_identity_sha256="d" * 64,
                    command_runtime_sha="b" * 40,
                ),
                FakeRunner(), root=root, execute=True,
            )

            self.assertIsNone(result)
            self.assertFalse((root / auto_integrator.UNBLOCK_REQUEST_INBOX).exists())

    def test_shared_unblock_ids_are_bounded_and_long_reasons_do_not_collide(self) -> None:
        source = "OPS-AUTO-INTEGRATOR-STATUS-AUTHORITY-PREREQUISITE-001"
        candidate = auto_integrator.TaskCandidate(
            task_id=source, title="Ready", owner="Codex", reviewer="Claude",
            branch=f"task/{source}", repository_slug="ajoe734/pantheon",
            raw_task={"generation": 3, "delivery_binding": {"pr": 44, "head_sha": "a" * 40}},
        )
        first = auto_integrator.unblock_task_id(
            candidate, "review-gate-approval-head-" + "a" * 80
        )
        second = auto_integrator.unblock_task_id(
            candidate, "review-gate-approval-head-" + "b" * 80
        )

        self.assertLessEqual(len(first), 96)
        self.assertLessEqual(len(second), 96)
        self.assertNotEqual(first, second)
        self.assertEqual(
            first,
            auto_integrator.unblock_contract.task_id(
                source, "review-gate-approval-head-" + "a" * 80,
                source_task_generation=3, repository_slug="ajoe734/pantheon",
                pr=44, head_sha="a" * 40,
            ),
        )

    def test_unblock_id_is_stable_for_same_candidate_and_changes_with_head_or_generation(self) -> None:
        def candidate(generation: int, head: str) -> auto_integrator.TaskCandidate:
            return auto_integrator.TaskCandidate(
                task_id="ABC-001", title="Ready", owner="Codex", reviewer="Claude",
                branch="task/ABC-001", repository_slug="ajoe734/pantheon",
                raw_task={"generation": generation, "delivery_binding": {"pr": 44, "head_sha": head}},
            )

        original = auto_integrator.unblock_task_id(candidate(7, "a" * 40), "ci-red")
        self.assertEqual(
            original,
            auto_integrator.unblock_task_id(candidate(7, "a" * 40), "ci-red"),
        )
        self.assertNotEqual(
            original,
            auto_integrator.unblock_task_id(candidate(8, "a" * 40), "ci-red"),
        )
        self.assertNotEqual(
            original,
            auto_integrator.unblock_task_id(candidate(7, "b" * 40), "ci-red"),
        )

    def test_unblock_identity_rejects_non_integer_generation_and_pr_at_producer(self) -> None:
        malformed = (True, 1.0, "1")
        for field in ("generation", "pr"):
            for value in malformed:
                with self.subTest(field=field, value=value):
                    raw_task = {
                        "generation": 7,
                        "delivery_binding": {"pr": 44, "head_sha": APPROVED_HEAD},
                    }
                    if field == "generation":
                        raw_task["generation"] = value
                    else:
                        raw_task["delivery_binding"]["pr"] = value
                    candidate = auto_integrator.TaskCandidate(
                        task_id="ABC-001", title="Ready", owner="Codex",
                        reviewer="Claude", branch="task/ABC-001",
                        repository_slug="ajoe734/pantheon", raw_task=raw_task,
                    )

                    with self.assertRaisesRegex(ValueError, field):
                        auto_integrator.unblock_task_id(candidate, "ci-red")
                    self.assertIsNone(auto_integrator.open_unblock_task(
                        candidate, "ci-red", "CI failed",
                        auto_integrator.Settings(
                            status_identity_sha256="d" * 64,
                            command_runtime_sha="b" * 40,
                        ),
                        FakeRunner(), root=REPO_ROOT, execute=True,
                    ))

    def test_terminal_receipt_prevents_identical_cron_request_republication(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            candidate = auto_integrator.TaskCandidate(
                task_id="ABC-001", title="Ready", owner="Codex", reviewer="Claude",
                branch="task/ABC-001", repository_slug="ajoe734/pantheon",
                raw_task={"generation": 7, "delivery_binding": {"pr": 44, "head_sha": APPROVED_HEAD}},
            )
            settings = auto_integrator.Settings(
                status_identity_sha256="d" * 64, command_runtime_sha="b" * 40,
            )
            expected = auto_integrator.open_unblock_task(
                candidate, "ci-red", "CI failed", settings, FakeRunner(),
                root=root, execute=True,
            )
            request = next((root / auto_integrator.UNBLOCK_REQUEST_INBOX).glob("*.json"))
            request_sha = request.stem
            request.unlink()
            receipt_dir = root / auto_integrator.unblock_contract.RECEIPT_ROOT / "processed"
            receipt_dir.mkdir(parents=True)
            (receipt_dir / f"{request_sha}.json").write_text(
                json.dumps({
                    "schema": auto_integrator.unblock_contract.RECEIPT_SCHEMA,
                    "request_sha256": request_sha, "outcome": "processed",
                    "detail": "materialized", "task_id": expected,
                    "processed_at": "2026-09-05T00:00:00Z",
                }),
                encoding="utf-8",
            )

            replay = auto_integrator.open_unblock_task(
                candidate, "ci-red", "CI failed", settings, FakeRunner(),
                root=root, execute=True,
            )

            self.assertEqual(replay, expected)
            self.assertEqual(list((root / auto_integrator.UNBLOCK_REQUEST_INBOX).glob("*.json")), [])

    def test_rejected_terminal_receipt_returns_no_task_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            candidate = auto_integrator.TaskCandidate(
                task_id="ABC-001", title="Ready", owner="Codex", reviewer="Claude",
                branch="task/ABC-001", repository_slug="ajoe734/pantheon",
                raw_task={"generation": 7, "delivery_binding": {"pr": 44, "head_sha": APPROVED_HEAD}},
            )
            settings = auto_integrator.Settings(
                status_identity_sha256="d" * 64, command_runtime_sha="b" * 40,
            )
            expected = auto_integrator.open_unblock_task(
                candidate, "ci-red", "CI failed", settings, FakeRunner(),
                root=root, execute=True,
            )
            request = next((root / auto_integrator.UNBLOCK_REQUEST_INBOX).glob("*.json"))
            request_sha = request.stem
            request.unlink()
            receipt_dir = root / auto_integrator.unblock_contract.RECEIPT_ROOT / "rejected"
            receipt_dir.mkdir(parents=True)
            (receipt_dir / f"{request_sha}.json").write_text(
                json.dumps({
                    "schema": auto_integrator.unblock_contract.RECEIPT_SCHEMA,
                    "request_sha256": request_sha, "outcome": "rejected",
                    "detail": "stale generation", "task_id": "",
                    "processed_at": "2026-09-05T00:00:00Z",
                }), encoding="utf-8",
            )

            replay = auto_integrator.open_unblock_task(
                candidate, "ci-red", "CI failed", settings, FakeRunner(),
                root=root, execute=True,
            )

            self.assertIsNotNone(expected)
            self.assertIsNone(replay)
            self.assertEqual(list((root / auto_integrator.UNBLOCK_REQUEST_INBOX).glob("*.json")), [])

    def test_coalesced_receipt_replay_requires_same_source_delivery_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            payload = {"source_task_id": "ABC-001", "repository_slug": "ajoe734/pantheon",
                       "pr": 44, "head_sha": APPROVED_HEAD, "unblock_task_id": "INTEGRATION-UNBLOCK-NEW"}
            name = auto_integrator.unblock_contract.request_filename(payload)
            directory = root / auto_integrator.unblock_contract.RECEIPT_ROOT / "processed"
            directory.mkdir(parents=True)
            receipt = {"schema": auto_integrator.unblock_contract.RECEIPT_SCHEMA,
                       "request_sha256": Path(name).stem, "outcome": "processed",
                       "task_id": "INTEGRATION-UNBLOCK-EXISTING",
                       "coalesced_identity": auto_integrator.unblock_contract.repair_identity(payload)}
            (directory / name).write_text(json.dumps(receipt))
            result = auto_integrator._write_unblock_request(root, payload)
            self.assertEqual(result.task_id, "INTEGRATION-UNBLOCK-EXISTING")
            receipt["coalesced_identity"]["head_sha"] = "c" * 40
            (directory / name).write_text(json.dumps(receipt))
            with self.assertRaises(auto_integrator.AutoIntegratorError):
                auto_integrator._write_unblock_request(root, payload)

    def test_processed_terminal_receipt_requires_exact_task_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            candidate = auto_integrator.TaskCandidate(
                task_id="ABC-001", title="Ready", owner="Codex", reviewer="Claude",
                branch="task/ABC-001", repository_slug="ajoe734/pantheon",
                raw_task={"generation": 7, "delivery_binding": {"pr": 44, "head_sha": APPROVED_HEAD}},
            )
            settings = auto_integrator.Settings(
                status_identity_sha256="d" * 64, command_runtime_sha="b" * 40,
            )
            auto_integrator.open_unblock_task(
                candidate, "ci-red", "CI failed", settings, FakeRunner(),
                root=root, execute=True,
            )
            request = next((root / auto_integrator.UNBLOCK_REQUEST_INBOX).glob("*.json"))
            request_sha = request.stem
            request.unlink()
            receipt_dir = root / auto_integrator.unblock_contract.RECEIPT_ROOT / "processed"
            receipt_dir.mkdir(parents=True)
            (receipt_dir / f"{request_sha}.json").write_text(
                json.dumps({
                    "schema": auto_integrator.unblock_contract.RECEIPT_SCHEMA,
                    "request_sha256": request_sha, "outcome": "processed",
                    "detail": "materialized", "task_id": "INTEGRATION-UNBLOCK-FORGED",
                    "processed_at": "2026-09-05T00:00:00Z",
                }), encoding="utf-8",
            )

            self.assertIsNone(auto_integrator.open_unblock_task(
                candidate, "ci-red", "CI failed", settings, FakeRunner(),
                root=root, execute=True,
            ))

    def test_invalid_generation_and_boolean_pr_fail_before_id_conversion(self) -> None:
        for generation, pr in (("7", 44), (7, True)):
            with self.subTest(generation=generation, pr=pr):
                candidate = auto_integrator.TaskCandidate(
                    task_id="ABC-001", title="Ready", owner="Codex", reviewer="Claude",
                    branch="task/ABC-001", repository_slug="ajoe734/pantheon",
                    raw_task={"generation": generation, "delivery_binding": {"pr": pr, "head_sha": APPROVED_HEAD}},
                )
                self.assertIsNone(auto_integrator.open_unblock_task(
                    candidate, "ci-red", "CI failed",
                    auto_integrator.Settings(
                        status_identity_sha256="d" * 64, command_runtime_sha="b" * 40,
                    ), FakeRunner(), root=REPO_ROOT, execute=True,
                ))

    def test_clean_disposable_exact_head_merge_uses_scoped_identity_and_lands_head(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        runner = FakeRunner(pr=green_pr(), merge_base_returncode=1)

        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(smoke_commands=("true",)),
            runner,
            execute=True,
            gate=approved_gate(),
        )

        self.assertEqual(result.action, "merged")
        merge_commands = [
            command
            for command in runner.commands
            if command[:1] == ["git"] and "merge" in command and "--abort" not in command
        ]
        self.assertEqual(len(merge_commands), 1)
        self.assertEqual(
            merge_commands[0][:5],
            [
                "git",
                "-c",
                "user.name=Pantheon Auto Integrator",
                "-c",
                "user.email=pantheon-auto-integrator@noreply.local",
            ],
        )
        self.assertIn("--no-edit", merge_commands[0])
        self.assertTrue(
            any(command[:4] == ["gh", "api", "--method", "PUT"] for command in runner.commands)
        )

    def test_execute_merges_when_rest_endpoint_returns_merged_true(self) -> None:
        """After merging an exact approved head, the integrator leaves the task
        review_approved for supervisor owned_finalize dispatch and never calls
        owner-only done without a lease."""

        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        runner = FakeRunner(pr=green_pr(number=44))

        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(smoke_commands=("true",)),
            runner,
            execute=True,
            gate=approved_gate(),
        )

        self.assertEqual(result.action, "merged")
        self.assertIn("left ABC-001 in review_approved for owner finalization", result.detail)
        self.assertTrue(
            any(command[:4] == ["gh", "api", "--method", "PUT"] for command in runner.commands)
        )
        self.assertFalse(
            any("scripts/ai_status.py" in " ".join(command) and "done" in command for command in runner.commands)
        )
        self.assertFalse(
            any("scripts/ai_status.py" in " ".join(command) and "assign" in command for command in runner.commands)
        )

    def test_operator_exact_head_merge_never_claims_reviewer_or_owner_finalization(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
            raw_task={
                "status": "review_approved",
                "operator_acceptance": {"mode": "operator_exact_head"},
            },
        )

        detail = auto_integrator.post_merge_task_handoff(candidate)

        self.assertIn("Human/Ops exact-head closeout", detail)
        self.assertIn("no owner finalization", detail)

    def test_final_revalidation_blocks_when_canonical_reviewer_changes(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        runner = FakeRunner(pr=green_pr(number=44))
        with tempfile.TemporaryDirectory() as tmp_dir:
            canonical_state = Path(tmp_dir) / "ai-status.json"
            canonical_state.write_text(
                json.dumps(
                    {
                        "tasks": [
                            {
                                "id": "ABC-001",
                                "title": "Ready",
                                "status": "review_approved",
                                "owner": "Codex",
                                "reviewer": "Gemini",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            result = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(smoke_commands=("true",)),
                runner,
                canonical_state_file=canonical_state,
                execute=True,
                gate=approved_gate(),
            )

        self.assertEqual(result.action, "blocked")
        self.assertIn("Canonical merge authority changed", result.detail)
        self.assertFalse(
            any(command[:4] == ["gh", "api", "--method", "PUT"] for command in runner.commands)
        )

    def test_final_revalidation_blocks_when_pr_head_changes_after_smoke(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        initial_pr = green_pr(number=44)
        moved_pr = {**initial_pr, "headRefOid": "f" * 40}
        runner = FakeRunner(pr=initial_pr)

        with mock.patch.object(
            auto_integrator,
            "fetch_pr_for_task",
            side_effect=[initial_pr, moved_pr],
        ) as fetch:
            result = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(smoke_commands=("true",)),
                runner,
                execute=True,
                gate=approved_gate(),
            )

        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(result.action, "blocked")
        self.assertIn("Canonical merge authority changed", result.detail)
        self.assertFalse(
            any(command[:4] == ["gh", "api", "--method", "PUT"] for command in runner.commands)
        )

    def test_final_github_timeouts_release_authority_locks_before_unblock(self) -> None:
        matchers = {
            "list": lambda command: command[:3] == ["gh", "pr", "list"],
            "view": lambda command: command[:3] == ["gh", "pr", "view"],
            "graphql": lambda command: command[:3] == ["gh", "api", "graphql"],
        }

        for label, matcher in matchers.items():
            with self.subTest(operation=label), tempfile.TemporaryDirectory() as tmp_dir:
                class TimeoutRunner(FakeRunner):
                    def run(self, args: Sequence[str], **kwargs: Any):  # type: ignore[override]
                        command = [str(item) for item in args]
                        if self.default_timeout is not None and matcher(command):
                            self.commands.append(command)
                            raise subprocess.TimeoutExpired(command, self.default_timeout)
                        return super().run(args, **kwargs)

                status_root = Path(tmp_dir)
                state_file = status_root / "ai-status.json"
                state_file.write_text(
                    json.dumps(approved_gate().state) + "\n", encoding="utf-8"
                )
                timed_pr = green_pr()
                if label == "graphql":
                    timed_pr["url"] = "https://github.com/ajoe734/pantheon/pull/44"
                runner = TimeoutRunner(pr=timed_pr)
                events: list[str] = []
                held = {"task": False, "activity": False}

                @contextmanager
                def task_lock(*_args: Any, **_kwargs: Any):
                    held["task"] = True
                    events.append("task_enter")
                    try:
                        yield
                    finally:
                        events.append("task_exit")
                        held["task"] = False

                @contextmanager
                def activity_lock(*_args: Any, **_kwargs: Any):
                    self.assertTrue(held["task"])
                    held["activity"] = True
                    events.append("activity_enter")
                    try:
                        yield
                    finally:
                        events.append("activity_exit")
                        held["activity"] = False

                def unblock(*_args: Any, **_kwargs: Any) -> str:
                    self.assertFalse(held["task"] or held["activity"])
                    events.append("unblock")
                    return "UNBLOCK"

                with mock.patch.object(
                    auto_integrator.orchestrator_common,
                    "canonical_task_state_lock_file",
                    task_lock,
                ), mock.patch.object(
                    auto_integrator.orchestrator_common,
                    "activity_audit_lock_file",
                    activity_lock,
                ), mock.patch.object(
                    auto_integrator, "open_unblock_task", side_effect=unblock
                ):
                    result = auto_integrator.integrate_candidate(
                        auto_integrator.TaskCandidate(
                            task_id="ABC-001",
                            title="Ready",
                            owner="Codex",
                            reviewer="Claude",
                            branch="task/ABC-001",
                        ),
                        auto_integrator.Settings(smoke_commands=("true",)),
                        runner,
                        status_root=status_root,
                        canonical_state_file=state_file,
                        execute=True,
                        gate=approved_gate(),
                    )

                self.assertEqual(result.action, "blocked")
                self.assertEqual(result.unblock_task_id, "UNBLOCK")
                self.assertEqual(
                    events,
                    ["task_enter", "activity_enter", "activity_exit", "task_exit", "unblock"],
                )
                self.assertIsNone(runner.default_timeout)

    def test_execute_waits_when_rest_endpoint_refuses_direct_merge(self) -> None:
        """A refusal never turns into a merge queue or auto-merge request."""

        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        runner = FakeRunner(pr=green_pr(number=44), merge_lands_synchronously=False)

        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(smoke_commands=("true",)),
            runner,
            execute=True,
            gate=approved_gate(),
        )

        self.assertEqual(result.action, "waiting")
        self.assertFalse(result.dry_run)
        self.assertTrue(
            any(command[:4] == ["gh", "api", "--method", "PUT"] for command in runner.commands)
        )
        self.assertFalse(
            any(command[:3] == ["gh", "pr", "merge"] for command in runner.commands)
        )
        self.assertFalse(
            any("scripts/ai_status.py" in " ".join(command) and "done" in command for command in runner.commands)
        )

    def test_execute_already_merged_pr_leaves_task_for_owner_finalization_without_unblock_or_done(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        runner = FakeRunner(pr=None, merged_pr=merged_pr())

        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=True,
            gate=approved_gate(pr_number=55),
        )

        self.assertEqual(result.action, "already_merged")
        self.assertEqual(result.pr_number, 55)
        self.assertIn("left ABC-001 in review_approved for owner finalization", result.detail)
        self.assertFalse(any("scripts/ai_status.py" in " ".join(command) and "done" in command for command in runner.commands))
        self.assertFalse(any("scripts/ai_status.py" in " ".join(command) and "assign" in command for command in runner.commands))
        self.assertFalse(any(command[:3] == ["gh", "pr", "merge"] for command in runner.commands))
        self.assertIn(["git", "merge-base", "--is-ancestor", "merge123", "origin/dev"], runner.commands)

    def test_dry_run_already_merged_pr(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        runner = FakeRunner(pr=None, merged_pr=merged_pr())

        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=False,
            gate=approved_gate(pr_number=55),
        )

        self.assertEqual(result.action, "already_merged")
        self.assertTrue(result.dry_run)
        self.assertIn("left ABC-001 in review_approved for owner finalization", result.detail)
        self.assertFalse(any(command[:3] == ["gh", "pr", "merge"] for command in runner.commands))

    def test_already_merged_reruns_are_idempotent_and_do_not_create_unblock_tasks(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        runner = FakeRunner(pr=None, merged_pr=merged_pr())
        gate = approved_gate(pr_number=55)

        first_result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=True,
            gate=gate,
        )
        self.assertEqual(first_result.action, "already_merged")
        self.assertIsNone(first_result.unblock_task_id)

        second_result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=True,
            gate=gate,
        )
        self.assertEqual(second_result.action, "already_merged")
        self.assertIsNone(second_result.unblock_task_id)
        self.assertFalse(any("scripts/ai_status.py" in " ".join(cmd) and "assign" in cmd for cmd in runner.commands))

    def test_missing_pr_still_opens_unblock_when_no_open_or_merged_pr(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        runner = FakeRunner(pr=None, merged_pr=None)

        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=True,
            gate=approved_gate(),
        )

        self.assertEqual(result.action, "blocked")
        self.assertIsNone(result.unblock_task_id)
        self.assertIn("No open or merged PR found", result.detail)


class SupersededCheckRunTests(unittest.TestCase):
    @staticmethod
    def run_item(name: str, conclusion: str, started: str, status: str = "COMPLETED") -> dict:
        return {
            "__typename": "CheckRun",
            "name": name,
            "workflowName": "CI",
            "status": status,
            "conclusion": conclusion,
            "startedAt": started,
        }

    def test_cancelled_runs_superseded_by_success_are_green(self) -> None:
        names = ["Smoke acceptance", "Docker build dry run"]
        rollup = [self.run_item(n, "CANCELLED", "2026-10-06T14:57:00Z") for n in names]
        rollup += [self.run_item(n, "SUCCESS", "2026-10-06T15:02:00Z") for n in names]
        self.assertEqual(auto_integrator.summarize_status_rollup(rollup).state, "green")
        rollup.reverse()
        self.assertEqual(auto_integrator.summarize_status_rollup(rollup).state, "green")

    def test_latest_failure_after_success_stays_red(self) -> None:
        rollup = [
            self.run_item("Smoke acceptance", "FAILURE", "2026-10-06T15:02:00Z"),
            self.run_item("Smoke acceptance", "SUCCESS", "2026-10-06T14:57:00Z"),
        ]
        summary = auto_integrator.summarize_status_rollup(rollup)
        self.assertEqual(summary.state, "red")
        self.assertEqual(summary.failing, ("Smoke acceptance",))

    def test_latest_queued_rerun_is_pending(self) -> None:
        rollup = [
            self.run_item("Smoke acceptance", "CANCELLED", "2026-10-06T14:57:00Z"),
            self.run_item("Smoke acceptance", "", "2026-10-06T15:02:00Z", "QUEUED"),
        ]
        self.assertEqual(auto_integrator.summarize_status_rollup(rollup).state, "pending")

    def test_all_failed_runs_stay_red_and_undated_fail_closed(self) -> None:
        failed = [
            self.run_item("Smoke acceptance", "FAILURE", "2026-10-06T14:57:00Z"),
            self.run_item("Smoke acceptance", "FAILURE", "2026-10-06T15:02:00Z"),
        ]
        self.assertEqual(auto_integrator.summarize_status_rollup(failed).state, "red")
        undated = [
            self.run_item("Smoke acceptance", "CANCELLED", "0001-01-01T00:00:00Z"),
            self.run_item("Smoke acceptance", "SUCCESS", "2026-10-06T15:02:00Z"),
        ]
        self.assertEqual(auto_integrator.summarize_status_rollup(undated).state, "red")

    def test_canonical_review_gate_uses_latest_run(self) -> None:
        name = auto_integrator.github_review_bridge.CANONICAL_REVIEW_CONTEXT
        rollup = [
            self.run_item(name, "CANCELLED", "2026-10-06T14:57:00Z"),
            self.run_item(name, "SUCCESS", "2026-10-06T15:02:00Z"),
        ]
        self.assertTrue(auto_integrator.is_canonical_review_gate_green(rollup))
        rollup.reverse()
        self.assertTrue(auto_integrator.is_canonical_review_gate_green(rollup))
        rollup[0]["startedAt"], rollup[1]["startedAt"] = "2026-10-06T14:00:00Z", "2026-10-06T16:00:00Z"
        self.assertFalse(auto_integrator.is_canonical_review_gate_green(rollup))


class CheckClassifierTests(unittest.TestCase):
    def test_non_required_diagnostic_failure_ignored_in_summary(self) -> None:
        summary = auto_integrator.summarize_status_rollup(
            [
                {"name": "Commit trailers", "conclusion": "SUCCESS", "status": "COMPLETED", "isRequired": True},
                {
                    "name": "Audit signed canonical review (not required issuer) (4741)",
                    "conclusion": "FAILURE",
                    "status": "COMPLETED",
                    "workflowName": "Canonical Review Attestation Audit",
                    "isRequired": False,
                },
            ]
        )
        self.assertEqual(summary.state, "green")
        self.assertEqual(summary.failing, ())
        self.assertEqual(summary.ignored_diagnostic, ("Audit signed canonical review (not required issuer) (4741)",))

    PUBLISHER = {
        "name": "Publish canonical review status",
        "workflowName": "Canonical Review Gate",
        "status": "COMPLETED",
        "isRequired": False,
    }

    def _fe985_rollup(self, publisher_overrides=None, canonical="SUCCESS"):
        rollup = [
            {"name": "Component merge gate", "status": "IN_PROGRESS", "isRequired": True},
            {"name": "Unit tests", "conclusion": "SUCCESS", "status": "COMPLETED", "isRequired": True},
            dict(self.PUBLISHER, conclusion="CANCELLED", **(publisher_overrides or {})),
        ]
        if canonical:
            rollup.append(
                {
                    "name": auto_integrator.github_review_bridge.CANONICAL_REVIEW_CONTEXT,
                    "state": canonical,
                    "isRequired": True,
                }
            )
        return rollup

    def test_optional_cancelled_publisher_with_canonical_success_waits(self) -> None:
        for workflow_name in ("Canonical Review Gate", "Pantheon canonical review gate"):
            with self.subTest(workflow_name=workflow_name):
                rollup = self._fe985_rollup({"workflowName": workflow_name})
                summary = auto_integrator.summarize_status_rollup(rollup)
                self.assertEqual(summary.state, "pending")
                self.assertEqual(summary.failing, ())
                self.assertEqual(summary.pending, ("Component merge gate",))
                self.assertIn("Publish canonical review status", summary.ignored_diagnostic)
                self.assertTrue(auto_integrator.is_canonical_review_gate_green(rollup))

    def test_optional_cancelled_publisher_does_not_block_green_merge(self) -> None:
        rollup = self._fe985_rollup()
        rollup[0] = {"name": "Component merge gate", "conclusion": "SUCCESS", "status": "COMPLETED", "isRequired": True}
        summary = auto_integrator.summarize_status_rollup(rollup)
        self.assertEqual(summary.state, "green")

    def test_canonical_failure_still_blocks_beside_cancelled_publisher(self) -> None:
        rollup = self._fe985_rollup(canonical="FAILURE")
        summary = auto_integrator.summarize_status_rollup(rollup)
        self.assertEqual(summary.state, "red")
        self.assertIn(auto_integrator.github_review_bridge.CANONICAL_REVIEW_CONTEXT, summary.failing)
        self.assertFalse(auto_integrator.is_canonical_review_gate_green(rollup))

    def test_missing_canonical_context_not_satisfied_by_successful_publisher(self) -> None:
        rollup = self._fe985_rollup(canonical=None)
        rollup[2]["conclusion"] = "SUCCESS"
        self.assertFalse(auto_integrator.is_canonical_review_gate_green(rollup))
        summary = auto_integrator.summarize_status_rollup(
            rollup,
            required_contexts=(auto_integrator.github_review_bridge.CANONICAL_REVIEW_CONTEXT,),
        )
        self.assertNotEqual(summary.state, "green")

    def test_cancelled_publisher_failure_modes_still_block(self) -> None:
        cases = {
            "required": {"isRequired": True},
            "unknown requiredness": {"isRequired": None},
            "unknown issuer workflow": {"workflowName": "Some Other Workflow"},
            "failed not cancelled": {"conclusion": "FAILURE"},
            "timed out": {"conclusion": "TIMED_OUT"},
        }
        for label, overrides in cases.items():
            with self.subTest(label):
                item = dict(self.PUBLISHER, conclusion="CANCELLED")
                item.update(overrides)
                if item.get("isRequired") is None:
                    del item["isRequired"]
                summary = auto_integrator.summarize_status_rollup([item])
                self.assertEqual(summary.state, "red")

    def test_other_optional_cancelled_check_with_same_workflow_still_blocks(self) -> None:
        item = dict(self.PUBLISHER, conclusion="CANCELLED", name="Some other job")
        summary = auto_integrator.summarize_status_rollup([item])
        self.assertEqual(summary.state, "red")

    def test_required_context_named_publisher_cannot_be_ignored(self) -> None:
        item = dict(self.PUBLISHER, conclusion="CANCELLED")
        summary = auto_integrator.summarize_status_rollup(
            [item], required_contexts=("Publish canonical review status",)
        )
        self.assertEqual(summary.state, "red")

    DOCS_CLASSIFIER = {
        "__typename": "CheckRun",
        "name": "Classify docs-only change",
        "workflowName": "Branch CI Gate",
        "status": "COMPLETED",
        "startedAt": "2026-12-04T01:01:32Z",
        "completedAt": "2026-12-04T01:10:08Z",
        "detailsUrl": "https://github.com/ajoe734/pantheon/actions/runs/47239936743/job/144728614449",
        "isRequired": False,
    }

    DEV_REQUIRED_CHECKS = (
        "Commit trailers",
        "Runtime mirror guard",
        "Smoke acceptance",
        "Service suites",
        "Pantheon canonical review gate",
    )

    def _pr8406_rollup(
        self,
        *,
        docs_overrides: dict[str, Any] | None = None,
        smoke_status: str = "IN_PROGRESS",
        smoke_conclusion: str = "",
        include_service_suites: bool = False,
        service_suites_conclusion: str = "SUCCESS",
        include_legs: bool = False,
        canonical_state: str = "SUCCESS",
    ) -> list[dict[str, Any]]:
        rollup: list[dict[str, Any]] = [
            {
                "__typename": "CheckRun",
                "name": "Commit trailers",
                "workflowName": "Branch CI Gate",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "startedAt": "2026-12-04T01:01:27Z",
                "completedAt": "2026-12-04T01:06:52Z",
                "isRequired": True,
            },
            {
                "__typename": "CheckRun",
                "name": "Runtime mirror guard",
                "workflowName": "Branch CI Gate",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "startedAt": "2026-12-04T01:01:32Z",
                "completedAt": "2026-12-04T01:09:26Z",
                "isRequired": True,
            },
            {
                "__typename": "CheckRun",
                "name": "Smoke acceptance",
                "workflowName": "Branch CI Gate",
                "status": smoke_status,
                "conclusion": smoke_conclusion,
                "startedAt": "2026-12-04T01:10:12Z",
                "completedAt": "0001-01-01T00:00:00Z" if smoke_status != "COMPLETED" else "2026-12-04T01:24:00Z",
                "isRequired": True,
            },
            {
                "__typename": "CheckRun",
                "name": "Publish canonical review status",
                "workflowName": "Canonical Review Gate",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "startedAt": "2026-12-04T01:02:53Z",
                "completedAt": "2026-12-04T01:03:10Z",
                "isRequired": False,
            },
            {
                "__typename": "StatusContext",
                "context": auto_integrator.github_review_bridge.CANONICAL_REVIEW_CONTEXT,
                "state": canonical_state,
                "startedAt": "2026-12-04T01:03:08Z",
                "isRequired": True,
            },
        ]
        if include_legs:
            for leg_name in (
                "Service suites (postgres)",
                "Service suites (heavy installs)",
                "Service suites (runtime)",
                "Service suites (misc)",
                "Test inventory guard",
                "Test sweep (shard 0)",
                "Test sweep (shard 1)",
            ):
                rollup.append(
                    {
                        "__typename": "CheckRun",
                        "name": leg_name,
                        "workflowName": "Branch CI Gate",
                        "status": "COMPLETED",
                        "conclusion": "SUCCESS",
                        "startedAt": "2026-12-04T01:13:50Z",
                        "completedAt": "2026-12-04T01:22:38Z",
                        "isRequired": False,
                    }
                )
        if include_service_suites:
            rollup.append(
                {
                    "__typename": "CheckRun",
                    "name": "Service suites",
                    "workflowName": "Branch CI Gate",
                    "status": "COMPLETED",
                    "conclusion": service_suites_conclusion,
                    "startedAt": "2026-12-04T01:24:05Z",
                    "completedAt": "2026-12-04T01:24:29Z",
                    "isRequired": True,
                }
            )
        docs_item = dict(self.DOCS_CLASSIFIER, conclusion="CANCELLED")
        if docs_overrides:
            docs_item.update(docs_overrides)
        if docs_item.get("isRequired") is None:
            docs_item.pop("isRequired", None)
        rollup.append(docs_item)
        return rollup

    def test_pr8406_optional_cancelled_docs_classifier_with_running_smoke_waits(self) -> None:
        rollup = self._pr8406_rollup()
        summary = auto_integrator.integration_status_rollup(
            rollup,
            review_bridge_is_required=True,
            required_contexts=self.DEV_REQUIRED_CHECKS,
        )
        self.assertEqual(summary.state, "pending")
        self.assertEqual(summary.failing, ())
        self.assertEqual(summary.pending, ("Smoke acceptance", "Service suites"))
        self.assertEqual(summary.ignored_diagnostic, ("Classify docs-only change",))

    def test_pr8406_integrate_candidate_waits_without_source_reopen_or_unblock(self) -> None:
        reviewed_head = "fb8e54eecf3dd8f1a4127c86f8c3af621d77194f"
        task_id = "MEMBER-BOOK-OFFICIAL-OPEN-COMPLETION-20261201"
        candidate = auto_integrator.TaskCandidate(
            task_id=task_id,
            title="Official-open completion",
            owner="Antigravity",
            reviewer="Codex",
            branch=f"task/{task_id}",
            raw_task={
                "id": task_id,
                "status": "review_approved",
                "owner": "Antigravity",
                "reviewer": "Codex",
                "generation": 8,
            },
        )
        pr = green_pr(number=8406, task_id=task_id)
        pr["url"] = "https://github.com/ajoe734/pantheon/pull/8406"
        pr["headRefOid"] = reviewed_head
        pr["mergeStateStatus"] = "BLOCKED"
        pr["commits"] = [{"oid": reviewed_head, "committedDate": "2026-12-04T00:49:23Z"}]
        # Omit isRequired on the raw PR rollup so integrate_candidate exercises
        # the real authenticated GraphQL requiredness enrichment path.
        pr["statusCheckRollup"] = [
            {k: v for k, v in item.items() if k != "isRequired"}
            for item in self._pr8406_rollup()
        ]
        gate = auto_integrator.ReviewGate(
            state={
                "tasks": [
                    {
                        "id": task_id,
                        "title": "Official-open completion",
                        "status": "review_approved",
                        "owner": "Antigravity",
                        "reviewer": "Codex",
                    }
                ]
            },
            events=[
                {
                    "ts": "2026-12-04T00:55:01Z",
                    "agent": "Codex",
                    "type": "review_approved",
                    "task_id": task_id,
                    "message": "Independent review passed on PR #8406 exact head.",
                    "review_binding": {
                        "pr": 8406,
                        "head_sha": reviewed_head,
                        "head_branch": f"task/{task_id}",
                        "base": "dev",
                    },
                }
            ],
        )
        config = {
            "review_gate": {"github_review_bridge_required": True},
            "branch_workflow": {
                "task_pr": {"required_status_checks": list(self.DEV_REQUIRED_CHECKS)}
            },
        }
        runner = FakeRunner(
            pr=pr,
            git_head=reviewed_head,
            requiredness_nodes=[
                {"__typename": "CheckRun", "name": "Commit trailers", "isRequired": True},
                {"__typename": "CheckRun", "name": "Runtime mirror guard", "isRequired": True},
                {"__typename": "CheckRun", "name": "Smoke acceptance", "isRequired": True},
                {"__typename": "CheckRun", "name": "Publish canonical review status", "isRequired": False},
                {"__typename": "CheckRun", "name": "Classify docs-only change", "isRequired": False},
                {"__typename": "StatusContext", "context": "Pantheon canonical review gate", "isRequired": True},
            ],
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            status_root = Path(tmpdir)
            result = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(),
                runner,
                execute=True,
                open_unblock=True,
                gate=gate,
                status_root=status_root,
                config=config,
            )
            self.assertEqual(result.action, "waiting")
            self.assertIsNone(result.unblock_task_id)
            self.assertIn("checks are pending; not merging", result.detail)
            self.assertIn("Classify docs-only change", result.detail)
            self.assertFalse(
                any("ai_status.py" in " ".join(cmd) for cmd in runner.commands),
                "waiting path must not emit source reopen or status mutation",
            )
            self.assertFalse(
                any("/merge" in " ".join(cmd) for cmd in runner.commands),
                "waiting path must not merge while required checks are pending",
            )
            inbox = status_root / auto_integrator.UNBLOCK_REQUEST_INBOX
            self.assertFalse(inbox.exists(), "waiting path must not enqueue a ci-red unblock request")

    def test_optional_cancelled_docs_classifier_allows_green_only_after_full_required_and_substantive_pass(self) -> None:
        # Cancelled docs classifier alone (with or without declared required contexts) never yields green.
        only_cancelled = [dict(self.DOCS_CLASSIFIER, conclusion="CANCELLED")]
        self.assertEqual(
            auto_integrator.integration_status_rollup(
                only_cancelled,
                review_bridge_is_required=True,
                required_contexts=self.DEV_REQUIRED_CHECKS,
            ).state,
            "pending",
        )
        self.assertEqual(
            auto_integrator.summarize_status_rollup(only_cancelled).state,
            "pending",
        )

        # Smoke passed, but Service suites still absent -> still pending.
        missing_suites = self._pr8406_rollup(
            smoke_status="COMPLETED",
            smoke_conclusion="SUCCESS",
            include_service_suites=False,
        )
        partial_summary = auto_integrator.integration_status_rollup(
            missing_suites,
            review_bridge_is_required=True,
            required_contexts=self.DEV_REQUIRED_CHECKS,
        )
        self.assertEqual(partial_summary.state, "pending")
        self.assertEqual(partial_summary.pending, ("Service suites",))

        # All five required checks and every substantive Service suites leg succeeded -> green.
        full_green = self._pr8406_rollup(
            smoke_status="COMPLETED",
            smoke_conclusion="SUCCESS",
            include_legs=True,
            include_service_suites=True,
            service_suites_conclusion="SUCCESS",
        )
        green_summary = auto_integrator.integration_status_rollup(
            full_green,
            review_bridge_is_required=True,
            required_contexts=self.DEV_REQUIRED_CHECKS,
        )
        self.assertEqual(green_summary.state, "green")
        self.assertEqual(green_summary.failing, ())
        self.assertEqual(green_summary.pending, ())
        self.assertEqual(green_summary.ignored_diagnostic, ("Classify docs-only change",))

    def test_optional_cancelled_docs_classifier_preserves_exact_head_review_authority(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        full_green = self._pr8406_rollup(
            smoke_status="COMPLETED",
            smoke_conclusion="SUCCESS",
            include_legs=True,
            include_service_suites=True,
        )
        config = {
            "review_gate": {"github_review_bridge_required": True},
            "branch_workflow": {
                "task_pr": {"required_status_checks": list(self.DEV_REQUIRED_CHECKS)}
            },
        }
        # Exact reviewed head -> eligible (would_merge in dry-run) with diagnostic note.
        pr_approved = green_pr(number=8406, task_id="ABC-001")
        pr_approved["url"] = "https://github.com/ajoe734/pantheon/pull/8406"
        pr_approved["statusCheckRollup"] = full_green
        res_ok = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            FakeRunner(pr=pr_approved),
            execute=False,
            gate=approved_gate(task_id="ABC-001", pr_number=8406),
            config=config,
        )
        self.assertEqual(res_ok.action, "would_merge")
        self.assertIn("Classify docs-only change", res_ok.detail)

        # Unreviewed head SHA -> still blocked by exact-head review gate despite green CI.
        pr_unreviewed = dict(pr_approved, headRefOid="b" * 40)
        res_unreviewed = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            FakeRunner(pr=pr_unreviewed),
            execute=False,
            gate=approved_gate(task_id="ABC-001", pr_number=8406),
            config=config,
        )
        self.assertEqual(res_unreviewed.action, "blocked")
        self.assertIn("approval_head_mismatch", res_unreviewed.detail)

    def test_docs_classifier_provenance_and_failure_modes_still_block(self) -> None:
        cases = {
            "required": {"isRequired": True},
            "unknown requiredness": {"isRequired": None},
            "missing workflow": {"workflowName": ""},
            "unknown issuer workflow": {"workflowName": "Some Other Workflow"},
            "stage0 workflow": {"workflowName": "Pantheon Stage 0 CI"},
            "canonical gate workflow": {"workflowName": "Canonical Review Gate"},
            "status context typename": {"__typename": "StatusContext"},
            "context without checkrun name": {"name": "", "context": "Classify docs-only change"},
            "failed not cancelled": {"conclusion": "FAILURE"},
            "timed out": {"conclusion": "TIMED_OUT"},
            "action required": {"conclusion": "ACTION_REQUIRED"},
            "startup failure": {"conclusion": "STARTUP_FAILURE"},
        }
        for label, overrides in cases.items():
            with self.subTest(label):
                rollup = self._pr8406_rollup(docs_overrides=overrides)
                summary = auto_integrator.integration_status_rollup(
                    rollup,
                    review_bridge_is_required=True,
                    required_contexts=self.DEV_REQUIRED_CHECKS,
                )
                self.assertEqual(summary.state, "red")
                self.assertIn("Classify docs-only change", summary.failing)

        # Missing, empty, whitespace, or null __typename must stay blocking even
        # when every required and substantive check passed.
        typename_cases: tuple[tuple[str, Any, bool], ...] = (
            ("missing typename", None, True),
            ("empty typename", "", False),
            ("whitespace typename", "   ", False),
            ("null typename", None, False),
        )
        for label, value, remove_key in typename_cases:
            for scenario, rollup_kwargs in (
                ("running smoke", {}),
                (
                    "all required and substantive checks passed",
                    {
                        "smoke_status": "COMPLETED",
                        "smoke_conclusion": "SUCCESS",
                        "include_legs": True,
                        "include_service_suites": True,
                        "service_suites_conclusion": "SUCCESS",
                    },
                ),
            ):
                with self.subTest(typename_case=label, scenario=scenario):
                    rollup = self._pr8406_rollup(**rollup_kwargs)
                    docs_item = rollup[-1]
                    if remove_key:
                        docs_item.pop("__typename", None)
                    else:
                        docs_item["__typename"] = value
                    self.assertFalse(
                        auto_integrator.is_ignorable_diagnostic(
                            docs_item,
                            review_bridge_is_required=True,
                            required_contexts=self.DEV_REQUIRED_CHECKS,
                        )
                    )
                    summary = auto_integrator.integration_status_rollup(
                        rollup,
                        review_bridge_is_required=True,
                        required_contexts=self.DEV_REQUIRED_CHECKS,
                    )
                    self.assertEqual(summary.state, "red")
                    self.assertIn("Classify docs-only change", summary.failing)
                    self.assertEqual(summary.ignored_diagnostic, ())

        # In-progress docs classifier is pending, not ignored.
        in_progress_rollup = self._pr8406_rollup(
            smoke_status="COMPLETED",
            smoke_conclusion="SUCCESS",
            include_legs=True,
            include_service_suites=True,
            docs_overrides={"status": "IN_PROGRESS", "conclusion": ""},
        )
        in_progress_summary = auto_integrator.integration_status_rollup(
            in_progress_rollup,
            review_bridge_is_required=True,
            required_contexts=self.DEV_REQUIRED_CHECKS,
        )
        self.assertEqual(in_progress_summary.state, "pending")
        self.assertEqual(in_progress_summary.pending, ("Classify docs-only change",))
        self.assertEqual(in_progress_summary.ignored_diagnostic, ())

    def test_docs_classifier_graphql_failure_or_missing_node_stays_blocking(self) -> None:
        raw_docs = {k: v for k, v in dict(self.DOCS_CLASSIFIER, conclusion="CANCELLED").items() if k != "isRequired"}
        pr = green_pr(number=8406)
        pr["url"] = "https://github.com/ajoe734/pantheon/pull/8406"
        pr["statusCheckRollup"] = [
            {
                "__typename": "CheckRun",
                "name": "Smoke acceptance",
                "workflowName": "Branch CI Gate",
                "status": "IN_PROGRESS",
                "conclusion": "",
            },
            raw_docs,
        ]
        # GraphQL failure -> isRequired absent -> fails closed as red.
        enriched_fail = auto_integrator.enrich_pr_status_rollup(
            pr, FakeRunner(requiredness_query_fails=True)
        )
        assert enriched_fail is not None
        summary_fail = auto_integrator.integration_status_rollup(
            enriched_fail["statusCheckRollup"],
            review_bridge_is_required=True,
            required_contexts=self.DEV_REQUIRED_CHECKS,
        )
        self.assertEqual(summary_fail.state, "red")
        self.assertIn("Classify docs-only change", summary_fail.failing)

        # GraphQL omits Classify docs-only change -> ambiguous -> fails closed as red.
        enriched_missing = auto_integrator.enrich_pr_status_rollup(
            pr,
            FakeRunner(
                requiredness_nodes=[
                    {"__typename": "CheckRun", "name": "Smoke acceptance", "isRequired": True}
                ]
            ),
        )
        assert enriched_missing is not None
        summary_missing = auto_integrator.integration_status_rollup(
            enriched_missing["statusCheckRollup"],
            review_bridge_is_required=True,
            required_contexts=self.DEV_REQUIRED_CHECKS,
        )
        self.assertEqual(summary_missing.state, "red")
        self.assertIn("Classify docs-only change", summary_missing.failing)

    def test_arbitrary_optional_branch_ci_cancellations_and_required_failures_still_block(self) -> None:
        for job_name in (
            "Service suites (postgres)",
            "Service suites (misc)",
            "Test sweep (shard 0)",
            "Python packaging provision",
            "Research suite",
            "Some other optional job",
        ):
            with self.subTest(optional_cancelled=job_name):
                item = dict(self.DOCS_CLASSIFIER, name=job_name, conclusion="CANCELLED")
                summary = auto_integrator.integration_status_rollup(
                    [item],
                    review_bridge_is_required=True,
                    required_contexts=self.DEV_REQUIRED_CHECKS,
                )
                self.assertEqual(summary.state, "red")
                self.assertIn(job_name, summary.failing)

        # Declared required context named "Classify docs-only change" can never be ignored.
        declared = auto_integrator.integration_status_rollup(
            [dict(self.DOCS_CLASSIFIER, conclusion="CANCELLED")],
            review_bridge_is_required=True,
            required_contexts=(*self.DEV_REQUIRED_CHECKS, "Classify docs-only change"),
        )
        self.assertEqual(declared.state, "red")
        self.assertIn("Classify docs-only change", declared.failing)

        # Required Smoke or Service suites failure/cancellation beside cancelled docs classifier still blocks.
        for label, kwargs in (
            ("smoke failed", {"smoke_status": "COMPLETED", "smoke_conclusion": "FAILURE"}),
            ("smoke cancelled", {"smoke_status": "COMPLETED", "smoke_conclusion": "CANCELLED"}),
            (
                "service suites failed",
                {
                    "smoke_status": "COMPLETED",
                    "smoke_conclusion": "SUCCESS",
                    "include_service_suites": True,
                    "service_suites_conclusion": "FAILURE",
                },
            ),
            ("canonical gate failed", {"canonical_state": "FAILURE"}),
        ):
            with self.subTest(label):
                rollup = self._pr8406_rollup(**kwargs)
                summary = auto_integrator.integration_status_rollup(
                    rollup,
                    review_bridge_is_required=True,
                    required_contexts=self.DEV_REQUIRED_CHECKS,
                )
                self.assertEqual(summary.state, "red")

    def test_branch_ci_workflow_runs_full_required_checks_when_docs_classifier_is_cancelled(self) -> None:
        """Audit .github/workflows/branch-ci.yml fail-open coverage when docs-only output is empty."""
        import yaml

        workflow = yaml.safe_load(
            (REPO_ROOT / ".github" / "workflows" / "branch-ci.yml").read_text(encoding="utf-8")
        )
        config = json.loads((REPO_ROOT / ".orchestrator" / "config.json").read_text(encoding="utf-8"))
        required = set(config["branch_workflow"]["task_pr"]["required_status_checks"])
        self.assertEqual(workflow["name"], "Branch CI Gate")
        jobs = workflow["jobs"]
        docs_job = jobs["docs-only"]
        self.assertEqual(docs_job["name"], auto_integrator.BRANCH_CI_DOCS_CLASSIFIER_CHECK)
        self.assertNotIn(docs_job["name"], required)

        # Smoke does not depend on docs-only job and keeps fail-open internal step.
        smoke_job = jobs["smoke"]
        self.assertNotIn("docs-only", smoke_job.get("needs") or [])
        smoke_classify = next(
            s for s in smoke_job["steps"] if s.get("id") == "docs_only"
        )
        self.assertTrue(smoke_classify.get("continue-on-error"))

        # Every required Service suites leg uses explicit !cancelled() and empty-output fail-open.
        service_suites = jobs["service-suites"]
        self.assertEqual(service_suites.get("if"), "${{ always() }}")
        self.assertIn("persona-owner-contract", service_suites["needs"])
        leg_ids = [
            n
            for n in service_suites["needs"]
            if n not in {"docs-only", "prepare-merge", "persona-owner-contract"}
        ]
        self.assertTrue(leg_ids)
        for leg_id in leg_ids:
            cond = str(jobs[leg_id].get("if") or "")
            self.assertIn("!cancelled()", cond, leg_id)
            self.assertIn("needs.docs-only.outputs.docs_only != 'true'", cond, leg_id)

        # Service suites aggregator rejects any skipped leg when DOCS_ONLY is empty.
        agg_run = service_suites["steps"][0]["run"]
        self.assertIn('[[ "$DOCS_ONLY" == "true" && "$r" == "skipped" ]]', agg_run)

    def test_non_required_actual_ci_failure_still_blocks(self) -> None:
        summary = auto_integrator.summarize_status_rollup(
            [
                {
                    "name": "Python packaging provision",
                    "conclusion": "FAILURE",
                    "status": "COMPLETED",
                    "workflowName": "Branch CI Gate",
                    "isRequired": False,
                }
            ]
        )

        self.assertEqual(summary.state, "red")
        self.assertEqual(summary.failing, ("Python packaging provision",))

    def test_non_required_failure_without_diagnostic_provenance_blocks(self) -> None:
        summary = auto_integrator.summarize_status_rollup(
            [
                {
                    "name": "Unattributed optional check",
                    "conclusion": "FAILURE",
                    "status": "COMPLETED",
                    "isRequired": False,
                }
            ]
        )

        self.assertEqual(summary.state, "red")
        self.assertEqual(summary.failing, ("Unattributed optional check",))

    def test_ambiguous_requiredness_treated_as_required_in_summary(self) -> None:
        summary = auto_integrator.summarize_status_rollup(
            [
                {"name": "Ambiguous check", "conclusion": "FAILURE", "status": "COMPLETED"},
            ]
        )
        self.assertEqual(summary.state, "red")
        self.assertEqual(summary.failing, ("Ambiguous check",))

    def test_graphql_enrichment_classifies_live_rollup_shape(self) -> None:
        pr = green_pr(number=4741)
        pr["url"] = "https://github.com/ajoe734/pantheon/pull/4741"
        pr["statusCheckRollup"] = [
            {
                "__typename": "CheckRun",
                "name": "Smoke acceptance",
                "conclusion": "SUCCESS",
                "status": "COMPLETED",
            },
            {
                "__typename": "CheckRun",
                "name": "Audit signed canonical review (not required issuer) (4741)",
                "conclusion": "FAILURE",
                "status": "COMPLETED",
                "workflowName": "Canonical Review Attestation Audit",
            },
        ]
        runner = FakeRunner(
            requiredness_nodes=[
                {"__typename": "CheckRun", "name": "Smoke acceptance", "isRequired": True},
                {
                    "__typename": "CheckRun",
                    "name": "Audit signed canonical review (not required issuer) (4741)",
                    "isRequired": False,
                },
            ]
        )

        enriched = auto_integrator.enrich_pr_status_rollup(pr, runner)
        self.assertIsNotNone(enriched)
        rollup = enriched["statusCheckRollup"]
        self.assertEqual([item["isRequired"] for item in rollup], [True, False])
        summary = auto_integrator.summarize_status_rollup(rollup)
        self.assertEqual(summary.state, "green")
        self.assertEqual(
            summary.ignored_diagnostic,
            ("Audit signed canonical review (not required issuer) (4741)",),
        )
        self.assertTrue(any(command[:3] == ["gh", "api", "graphql"] for command in runner.commands))

    def test_graphql_failure_leaves_failing_check_ambiguous_and_blocking(self) -> None:
        pr = green_pr(number=4741)
        pr["url"] = "https://github.com/ajoe734/pantheon/pull/4741"
        pr["statusCheckRollup"] = [
            {
                "__typename": "CheckRun",
                "name": "Audit signed canonical review (not required issuer) (4741)",
                "conclusion": "FAILURE",
                "status": "COMPLETED",
            }
        ]
        runner = FakeRunner(requiredness_query_fails=True)

        enriched = auto_integrator.enrich_pr_status_rollup(pr, runner)
        self.assertIsNotNone(enriched)
        summary = auto_integrator.summarize_status_rollup(enriched["statusCheckRollup"])
        self.assertEqual(summary.state, "red")
        self.assertEqual(
            summary.failing,
            ("Audit signed canonical review (not required issuer) (4741)",),
        )

    def test_unmatched_graphql_check_remains_ambiguous_and_blocking(self) -> None:
        pr = green_pr(number=4741)
        pr["url"] = "https://github.com/ajoe734/pantheon/pull/4741"
        pr["statusCheckRollup"] = [
            {
                "__typename": "CheckRun",
                "name": "Unmatched failure",
                "conclusion": "FAILURE",
                "status": "COMPLETED",
            }
        ]
        runner = FakeRunner(
            requiredness_nodes=[
                {"__typename": "CheckRun", "name": "Different check", "isRequired": False}
            ]
        )

        enriched = auto_integrator.enrich_pr_status_rollup(pr, runner)
        self.assertIsNotNone(enriched)
        summary = auto_integrator.summarize_status_rollup(enriched["statusCheckRollup"])
        self.assertEqual(summary.state, "red")
        self.assertEqual(summary.failing, ("Unmatched failure",))

    def test_duplicate_graphql_identity_is_required_if_any_match_is_required(self) -> None:
        runner = FakeRunner(
            requiredness_nodes=[
                {"__typename": "CheckRun", "name": "Smoke acceptance", "isRequired": False},
                {"__typename": "CheckRun", "name": "Smoke acceptance", "isRequired": True},
            ]
        )

        requiredness = auto_integrator.fetch_is_required_map(
            runner,
            "https://github.com/ajoe734/pantheon/pull/4741",
            4741,
        )

        self.assertIs(requiredness[("CheckRun", "Smoke acceptance")], True)

    def test_pr_4741_shaped_diagnostic_failure_allows_merge(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="SUP-PROVIDER-REPORT-CALL-SIGNATURE-20260811",
            title="add evidence",
            owner="Antigravity2",
            reviewer="Codex2",
            branch="task/SUP-PROVIDER-REPORT-CALL-SIGNATURE-20260811",
        )
        pr = green_pr()
        pr.update(
            {
                "number": 4741,
                "headRefName": "task/SUP-PROVIDER-REPORT-CALL-SIGNATURE-20260811",
                "mergeStateStatus": "UNSTABLE",
                "statusCheckRollup": [
                    {"name": "Commit trailers", "conclusion": "SUCCESS", "status": "COMPLETED", "isRequired": True},
                    {"name": "Runtime mirror guard", "conclusion": "SUCCESS", "status": "COMPLETED", "isRequired": True},
                    {"name": "Smoke acceptance", "state": "SUCCESS", "isRequired": True},
                    {"name": "Service suites", "conclusion": "SUCCESS", "status": "COMPLETED", "isRequired": True},
                    {"name": "Pantheon canonical review gate", "state": "SUCCESS", "isRequired": True},
                    {
                        "name": "Audit signed canonical review (not required issuer) (4741)",
                        "conclusion": "FAILURE",
                        "status": "COMPLETED",
                        "workflowName": "Canonical Review Attestation Audit",
                        "isRequired": False,
                    },
                ],
            }
        )
        runner = FakeRunner(pr=pr)
        gate = approved_gate(task_id="SUP-PROVIDER-REPORT-CALL-SIGNATURE-20260811", pr_number=4741)
        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(smoke_commands=("true",)),
            runner,
            execute=False,
            gate=gate,
        )
        self.assertEqual(result.action, "would_merge")
        self.assertIn("Ignored explicitly non-required diagnostics", result.detail)

    def test_required_check_failure_blocks_integration(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        pr = green_pr()
        pr["statusCheckRollup"] = [
            {"name": "Smoke acceptance", "conclusion": "FAILURE", "status": "COMPLETED", "isRequired": True}
        ]
        runner = FakeRunner(pr=pr)
        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=True,
            gate=approved_gate(),
        )
        self.assertEqual(result.action, "blocked")

    def test_ambiguous_requiredness_failure_blocks_integration(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        pr = green_pr()
        pr["statusCheckRollup"] = [
            {"name": "Ambiguous check", "conclusion": "FAILURE", "status": "COMPLETED"}
        ]
        runner = FakeRunner(pr=pr)
        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=True,
            gate=approved_gate(),
        )
        self.assertEqual(result.action, "blocked")
        self.assertIn("Ambiguous check", result.detail)

    def test_failing_trailer_check_blocks_integration(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        pr = green_pr()
        pr["statusCheckRollup"] = [
            {"name": "Commit trailers", "conclusion": "FAILURE", "status": "COMPLETED", "isRequired": True}
        ]
        runner = FakeRunner(pr=pr)
        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=True,
            gate=approved_gate(),
        )
        self.assertEqual(result.action, "blocked")
        self.assertIn("Commit trailers", result.detail)

    def test_canonical_review_gate_failure_blocks_integration(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        pr = green_pr()
        pr["statusCheckRollup"].append(
            {"name": "Pantheon canonical review gate", "state": "FAILURE", "isRequired": True}
        )
        required_bridge_config = {
            "review_gate": {"github_review_bridge_required": True},
            "branch_workflow": {
                "task_pr": {
                    "required_status_checks": [
                        "Commit trailers",
                        "Runtime mirror guard",
                        "Smoke acceptance",
                        "Pantheon canonical review gate",
                    ]
                }
            },
        }
        runner = FakeRunner(pr=pr)
        reopen_ref = f"refs/tags/{auto_integrator.github_review_bridge.review_proof_tag_name(decision='reopen', head_sha=APPROVED_HEAD)}"
        runner.tag_payloads[reopen_ref] = {"ref": reopen_ref, "object": {"sha": APPROVED_HEAD, "type": "commit"}}
        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=True,
            gate=approved_gate(),
            config=required_bridge_config,
        )
        self.assertEqual(result.action, "blocked")

    def test_temporary_bridge_bypass_ignores_only_the_legacy_gate_status(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        pr = green_pr()
        pr["statusCheckRollup"].append(
            {
                "name": "Pantheon canonical review gate",
                "state": "FAILURE",
                "isRequired": True,
            }
        )
        valid_false_config = {
            "review_gate": {"github_review_bridge_required": False},
            "branch_workflow": {
                "task_pr": {
                    "required_status_checks": [
                        "Commit trailers",
                        "Runtime mirror guard",
                        "Smoke acceptance",
                    ]
                }
            },
        }
        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            FakeRunner(pr=pr),
            execute=False,
            gate=approved_gate(),
            config=valid_false_config,
        )
        self.assertEqual(result.action, "would_merge")
        self.assertIn("Ignored explicitly non-required diagnostics: Pantheon canonical review gate", result.detail)

    def test_valid_false_mode_declared_check_failure_blocks(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        pr = green_pr()
        pr["statusCheckRollup"] = [
            {"name": "Commit trailers", "conclusion": "SUCCESS", "status": "COMPLETED"},
            {"name": "Smoke acceptance", "state": "FAILURE"},
            {
                "name": "Pantheon canonical review gate",
                "state": "FAILURE",
                "isRequired": False,
            },
        ]
        valid_false_config = {
            "review_gate": {"github_review_bridge_required": False},
            "branch_workflow": {
                "task_pr": {
                    "required_status_checks": [
                        "Commit trailers",
                        "Runtime mirror guard",
                        "Smoke acceptance",
                    ]
                }
            },
        }
        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            FakeRunner(pr=pr),
            execute=False,
            gate=approved_gate(),
            config=valid_false_config,
        )
        self.assertEqual(result.action, "blocked")
        self.assertIn("failing checks: Smoke acceptance", result.detail)

    def test_valid_false_mode_declared_check_pending_waits(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        pr = green_pr()
        pr["statusCheckRollup"] = [
            {"name": "Commit trailers", "conclusion": "SUCCESS", "status": "COMPLETED"},
            {"name": "Smoke acceptance", "state": "PENDING"},
            {
                "name": "Pantheon canonical review gate",
                "state": "FAILURE",
                "isRequired": False,
            },
        ]
        valid_false_config = {
            "review_gate": {"github_review_bridge_required": False},
            "branch_workflow": {
                "task_pr": {
                    "required_status_checks": [
                        "Commit trailers",
                        "Runtime mirror guard",
                        "Smoke acceptance",
                    ]
                }
            },
        }
        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            FakeRunner(pr=pr),
            execute=False,
            gate=approved_gate(),
            config=valid_false_config,
        )
        self.assertEqual(result.action, "waiting")
        self.assertIn("checks are pending; not merging", result.detail)

    def test_contradictory_review_bridge_config_blocks_fail_closed(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        pr = green_pr()
        contradictory_config = {
            "review_gate": {"github_review_bridge_required": False},
            "branch_workflow": {
                "task_pr": {
                    "required_status_checks": [
                        "Commit trailers",
                        "Runtime mirror guard",
                        "Smoke acceptance",
                        "Pantheon canonical review gate",
                    ]
                }
            },
        }
        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            FakeRunner(pr=pr),
            execute=False,
            gate=approved_gate(),
            config=contradictory_config,
        )
        self.assertEqual(result.action, "blocked")
        self.assertIn("contradictory or invalid review bridge policy", result.detail)

    def test_valid_true_mode_canonical_gate_failure_blocks(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        pr = green_pr()
        pr["statusCheckRollup"].append(
            {
                "name": "Pantheon canonical review gate",
                "state": "FAILURE",
                "isRequired": True,
            }
        )
        valid_true_config = {
            "review_gate": {"github_review_bridge_required": True},
            "branch_workflow": {
                "task_pr": {
                    "required_status_checks": [
                        "Commit trailers",
                        "Runtime mirror guard",
                        "Smoke acceptance",
                        "Pantheon canonical review gate",
                    ]
                }
            },
        }
        # FakeRunner with no operator-accept proof tag on an operator-accepted task
        # cannot self-heal a reviewer approve proof; it waits without merging.
        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            FakeRunner(pr=pr),
            execute=False,
            gate=operator_accepted_gate(),
            config=valid_true_config,
        )
        self.assertEqual(result.action, "waiting")
        self.assertIsNone(result.unblock_task_id)
        self.assertIn("no independent reviewer approval", result.detail)

    def test_exact_head_drift_blocks_integration(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        pr = green_pr()
        pr["headRefOid"] = "f" * 40
        runner = FakeRunner(pr=pr)
        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=True,
            gate=approved_gate(),
        )
        self.assertEqual(result.action, "blocked")
        self.assertTrue("approval_head_mismatch" in result.detail or "head_changed_after_approval" in result.detail)

    def test_execute_final_invalid_policy_publishes_repair_without_merge(self) -> None:
        import supervisor

        # Start with valid policy; model invalid policy appearing during smoke,
        # so the real final revalidation and exception handler must run.
        for invalid_config in (
            {},
            {"review_gate": "malformed"},
            {"review_gate": {"github_review_bridge_required": False},
             "branch_workflow": {"task_pr": {"required_status_checks": [
                 "Commit trailers", "Runtime mirror guard", "Smoke acceptance",
                 "Pantheon canonical review gate",
             ]}}},
        ):
            with self.subTest(config=invalid_config), tempfile.TemporaryDirectory() as tmp_dir:
                status_root = Path(tmp_dir) / "status"
                status_root.mkdir()
                candidate = auto_integrator.TaskCandidate(
                    task_id="ABC-001", title="Ready", owner="Codex", reviewer="Claude",
                    branch="task/ABC-001",
                    raw_task={"generation": 7, "delivery_binding": {
                        "pr": 44, "head_sha": APPROVED_HEAD,
                    }},
                )
                consumer_config = {"paths": {
                    "status_file": str(status_root / "ai-status.json"),
                    "activity_log": str(status_root / "ai-activity-log.jsonl"),
                }}
                consumer_config["task_state_store"] = {
                    "mode": "authoritative", "event_log": str(Path(tmp_dir) / "tasks.jsonl"),
                }
                source = dict(candidate.raw_task) | {
                    "id": candidate.task_id, "status": "review_approved",
                    "owner": "Codex", "reviewer": "Claude", "target_repo": "pantheon",
                }
                task_state_store.append_state_commit(
                    consumer_config["task_state_store"]["event_log"],
                    {"tasks": [source], "blockers": [], "handoffs": []}, source="test-seed",
                )
                config = {
                    "review_gate": {"github_review_bridge_required": False},
                    "branch_workflow": {"task_pr": {"required_status_checks": [
                        "Commit trailers", "Runtime mirror guard", "Smoke acceptance",
                    ]}},
                }
                runner = FakeRunner(pr=green_pr())

                run_smoke = auto_integrator.run_rebase_smoke

                def change_policy(*args, **kwargs):
                    outcome = run_smoke(*args, **kwargs)
                    config.clear()
                    config.update(invalid_config)
                    return outcome

                with mock.patch.object(
                    auto_integrator, "run_rebase_smoke", side_effect=change_policy,
                ) as smoke, mock.patch.object(
                    auto_integrator, "_record_merge_integration_receipt",
                ) as receipt:
                    result = auto_integrator.integrate_candidate(
                        candidate,
                        auto_integrator.Settings(
                            status_identity_sha256=supervisor.canonical_task_state_identity(
                                consumer_config
                            )["identity_sha256"],
                            command_runtime_sha="b" * 40,
                        ),
                        runner, status_root=status_root, execute=True,
                        gate=approved_gate(), config=config,
                    )
                smoke.assert_called_once()
                receipt.assert_not_called()
                reason = "contradictory-review-bridge-policy"
                self.assertEqual(result.action, "blocked")
                self.assertIn("failed final merge revalidation", result.detail)
                self.assertEqual(result.unblock_task_id,
                                 auto_integrator.unblock_task_id(candidate, reason))
                requests = list((status_root / auto_integrator.UNBLOCK_REQUEST_INBOX).glob("*.json"))
                self.assertEqual(len(requests), 1)
                request = json.loads(requests[0].read_text())
                self.assertEqual(request["reason"], reason)
                self.assertEqual(request["unblock_task_id"], result.unblock_task_id)
                self.assertEqual(request["source_task_generation"], 7)
                self.assertEqual(request["head_sha"], APPROVED_HEAD)
                self.assertEqual(request["pr"], 44)
                self.assertFalse(any(
                    command[:4] == ["gh", "api", "--method", "PUT"]
                    or command[:3] == ["gh", "pr", "merge"]
                    for command in runner.commands
                ))

                with mock.patch.object(
                    supervisor, "status_command_runtime_env", return_value={
                        "PANTHEON_COMMAND_ROOT": "/runtime/" + "b" * 40,
                        "PANTHEON_COMMAND_RUNTIME_SHA": "b" * 40,
                    },
                ), mock.patch.object(supervisor, "sync_status_pipeline", return_value=True):
                    self.assertTrue(supervisor.materialize_auto_integrator_unblock_requests(consumer_config))
                    self.assertFalse(supervisor.materialize_auto_integrator_unblock_requests(consumer_config))
                snapshot = task_state_store.load_snapshot(consumer_config["task_state_store"]["event_log"])
                tasks = {task["id"]: task for task in snapshot["state"]["tasks"]}
                self.assertEqual(tasks[candidate.task_id], source)
                repair = tasks[result.unblock_task_id]
                self.assertEqual(repair["status"], "todo")
                self.assertEqual(repair["auto_created_by"], "supervisor:auto_integrator_unblock_request")
                self.assertEqual(repair["unblock_request"]["head_sha"], APPROVED_HEAD)

    def test_revalidate_before_merge_rejects_contradictory_policy(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        gate = approved_gate()
        settings = auto_integrator.Settings()
        decision = gate.decide(candidate, green_pr(), settings)
        contradictory_config = {
            "review_gate": {"github_review_bridge_required": False},
            "branch_workflow": {
                "task_pr": {
                    "required_status_checks": [
                        "Commit trailers",
                        "Runtime mirror guard",
                        "Smoke acceptance",
                        "Pantheon canonical review gate",
                    ]
                }
            },
        }
        with self.assertRaises(auto_integrator.FinalMergeRevalidationError) as ctx:
            auto_integrator.revalidate_before_merge(
                candidate,
                auto_integrator.Settings(),
                FakeRunner(pr=green_pr()),
                root=Path("/tmp"),
                status_root=Path("/tmp"),
                canonical_state_file=None,
                prior_gate=gate,
                prior_decision=decision,
                prior_pr_number=44,
                config=contradictory_config,
            )
        self.assertEqual(ctx.exception.reason, "contradictory-review-bridge-policy")

    def test_integrate_candidate_empty_config_returns_blocked(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        runner = FakeRunner(pr=green_pr())
        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=False,
            gate=approved_gate(),
            config={},
        )
        self.assertEqual(result.action, "blocked")
        self.assertIn("contradictory or invalid review bridge policy", result.detail)

    def test_integrate_candidate_missing_or_malformed_sections_returns_blocked(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        runner = FakeRunner(pr=green_pr())

        # Missing review_gate
        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=False,
            gate=approved_gate(),
            config={"branch_workflow": {"task_pr": {"required_status_checks": ["Commit trailers"]}}},
        )
        self.assertEqual(result.action, "blocked")
        self.assertIn("contradictory or invalid review bridge policy", result.detail)

        # Missing branch_workflow
        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=False,
            gate=approved_gate(),
            config={"review_gate": {"github_review_bridge_required": False}},
        )
        self.assertEqual(result.action, "blocked")
        self.assertIn("contradictory or invalid review bridge policy", result.detail)

        # Malformed whole section
        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=False,
            gate=approved_gate(),
            config={"review_gate": "invalid", "branch_workflow": 123},
        )
        self.assertEqual(result.action, "blocked")
        self.assertIn("contradictory or invalid review bridge policy", result.detail)

    def test_integration_status_rollup_with_only_disabled_canonical_failure_returns_pending(self) -> None:
        declared_checks = ("Commit trailers", "Runtime mirror guard", "Smoke acceptance")
        rollup = [
            {
                "name": "Audit signed canonical review (not required issuer) (4741)",
                "conclusion": "FAILURE",
                "status": "COMPLETED",
                "workflowName": "Canonical Review Attestation Audit",
                "isRequired": False,
            }
        ]
        summary = auto_integrator.integration_status_rollup(
            rollup,
            review_bridge_is_required=False,
            required_contexts=declared_checks,
        )
        self.assertEqual(summary.state, "pending")
        self.assertEqual(summary.failing, ())
        self.assertEqual(summary.pending, declared_checks)
        self.assertEqual(
            summary.ignored_diagnostic,
            ("Audit signed canonical review (not required issuer) (4741)",),
        )

    def test_taskstore_approved_candidate_waits_when_declared_checks_absent(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        pr = green_pr()
        # All three declared checks are absent from rollup: only disabled canonical failure is present
        pr["statusCheckRollup"] = [
            {
                "name": "Audit signed canonical review (not required issuer) (4741)",
                "conclusion": "FAILURE",
                "status": "COMPLETED",
                "workflowName": "Canonical Review Attestation Audit",
                "isRequired": False,
            }
        ]
        valid_false_config = {
            "review_gate": {"github_review_bridge_required": False},
            "branch_workflow": {
                "task_pr": {
                    "required_status_checks": [
                        "Commit trailers",
                        "Runtime mirror guard",
                        "Smoke acceptance",
                    ]
                }
            },
        }
        runner = FakeRunner(pr=pr)
        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=False,
            gate=approved_gate(),
            config=valid_false_config,
        )
        self.assertEqual(result.action, "waiting")
        self.assertIn("checks are pending; not merging", result.detail)
        self.assertNotIn("would_merge", result.action)

    def test_declared_smoke_acceptance_failure_with_diagnostic_workflow_blocks(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        pr = green_pr()
        pr["statusCheckRollup"] = [
            {"name": "Commit trailers", "conclusion": "SUCCESS", "status": "COMPLETED"},
            {"name": "Runtime mirror guard", "conclusion": "SUCCESS", "status": "COMPLETED"},
            {
                "name": "Smoke acceptance",
                "conclusion": "FAILURE",
                "status": "COMPLETED",
                "workflowName": "Canonical Review Attestation Audit",
                "isRequired": False,
            },
        ]
        valid_false_config = {
            "review_gate": {"github_review_bridge_required": False},
            "branch_workflow": {
                "task_pr": {
                    "required_status_checks": [
                        "Commit trailers",
                        "Runtime mirror guard",
                        "Smoke acceptance",
                    ]
                }
            },
        }
        runner = FakeRunner(pr=pr)
        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=False,
            gate=approved_gate(),
            config=valid_false_config,
        )
        self.assertEqual(result.action, "blocked")
        self.assertIn("failing checks: Smoke acceptance", result.detail)

    def test_revalidate_before_merge_rejects_empty_absent_and_malformed_policy(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        gate = approved_gate()
        settings = auto_integrator.Settings()
        decision = gate.decide(candidate, green_pr(), settings)
        runner = FakeRunner(pr=green_pr())

        for invalid_cfg in (
            {},
            {"review_gate": {}},
            {"review_gate": {"github_review_bridge_required": False}},
            {"branch_workflow": {"task_pr": {"required_status_checks": ["Commit trailers"]}}},
            {"review_gate": "not a dict", "branch_workflow": None},
        ):
            with self.subTest(invalid_cfg=invalid_cfg):
                with self.assertRaises(auto_integrator.FinalMergeRevalidationError) as ctx:
                    auto_integrator.revalidate_before_merge(
                        candidate,
                        settings,
                        runner,
                        root=Path("/tmp"),
                        status_root=Path("/tmp"),
                        canonical_state_file=None,
                        prior_gate=gate,
                        prior_decision=decision,
                        prior_pr_number=44,
                        config=invalid_cfg,
                    )
                self.assertEqual(ctx.exception.reason, "contradictory-review-bridge-policy")

    def test_execute_path_never_merges_or_records_receipt_on_missing_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            status_root = Path(tmp_dir)
            candidate = auto_integrator.TaskCandidate(
                task_id="ABC-001",
                title="Ready",
                owner="Codex",
                reviewer="Claude",
                branch="task/ABC-001",
                raw_task={"generation": 1, "delivery_binding": {"pr": 44, "head_sha": APPROVED_HEAD}},
            )
            pr = green_pr(number=44)
            # Declared checks completely absent
            pr["statusCheckRollup"] = []
            runner = FakeRunner(pr=pr)
            valid_false_config = {
                "review_gate": {"github_review_bridge_required": False},
                "branch_workflow": {
                    "task_pr": {
                        "required_status_checks": [
                            "Commit trailers",
                            "Runtime mirror guard",
                            "Smoke acceptance",
                        ]
                    }
                },
            }
            with mock.patch.object(auto_integrator, "_record_merge_integration_receipt") as mock_record:
                result = auto_integrator.integrate_candidate(
                    candidate,
                    auto_integrator.Settings(
                        status_identity_sha256="d" * 64,
                        command_runtime_sha="b" * 40,
                    ),
                    runner,
                    status_root=status_root,
                    execute=True,
                    gate=approved_gate(),
                    config=valid_false_config,
                )
            self.assertEqual(result.action, "waiting")
            self.assertFalse(any("repos/ajoe734/pantheon/pulls/44/merge" in " ".join(cmd) for cmd in runner.commands))
            mock_record.assert_not_called()

    def test_execute_path_never_merges_or_records_receipt_on_failing_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            status_root = Path(tmp_dir)
            candidate = auto_integrator.TaskCandidate(
                task_id="ABC-001",
                title="Ready",
                owner="Codex",
                reviewer="Claude",
                branch="task/ABC-001",
                raw_task={"generation": 1, "delivery_binding": {"pr": 44, "head_sha": APPROVED_HEAD}},
            )
            pr = green_pr(number=44)
            pr["statusCheckRollup"] = [
                {"name": "Commit trailers", "conclusion": "SUCCESS", "status": "COMPLETED"},
                {"name": "Runtime mirror guard", "conclusion": "SUCCESS", "status": "COMPLETED"},
                {"name": "Smoke acceptance", "conclusion": "FAILURE", "status": "COMPLETED"},
            ]
            runner = FakeRunner(pr=pr)
            valid_false_config = {
                "review_gate": {"github_review_bridge_required": False},
                "branch_workflow": {
                    "task_pr": {
                        "required_status_checks": [
                            "Commit trailers",
                            "Runtime mirror guard",
                            "Smoke acceptance",
                        ]
                    }
                },
            }
            with mock.patch.object(auto_integrator, "_record_merge_integration_receipt") as mock_record:
                result = auto_integrator.integrate_candidate(
                    candidate,
                    auto_integrator.Settings(
                        status_identity_sha256="d" * 64,
                        command_runtime_sha="b" * 40,
                    ),
                    runner,
                    status_root=status_root,
                    execute=True,
                    gate=approved_gate(),
                    config=valid_false_config,
                )
            self.assertEqual(result.action, "blocked")
            self.assertFalse(any("repos/ajoe734/pantheon/pulls/44/merge" in " ".join(cmd) for cmd in runner.commands))
            mock_record.assert_not_called()

    def test_execute_path_never_merges_or_records_receipt_on_pending_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            status_root = Path(tmp_dir)
            candidate = auto_integrator.TaskCandidate(
                task_id="ABC-001",
                title="Ready",
                owner="Codex",
                reviewer="Claude",
                branch="task/ABC-001",
                raw_task={"generation": 1, "delivery_binding": {"pr": 44, "head_sha": APPROVED_HEAD}},
            )
            pr = green_pr(number=44)
            pr["statusCheckRollup"] = [
                {"name": "Commit trailers", "conclusion": "SUCCESS", "status": "COMPLETED"},
                {"name": "Runtime mirror guard", "conclusion": "SUCCESS", "status": "COMPLETED"},
                {"name": "Smoke acceptance", "status": "IN_PROGRESS"},
            ]
            runner = FakeRunner(pr=pr)
            valid_false_config = {
                "review_gate": {"github_review_bridge_required": False},
                "branch_workflow": {
                    "task_pr": {
                        "required_status_checks": [
                            "Commit trailers",
                            "Runtime mirror guard",
                            "Smoke acceptance",
                        ]
                    }
                },
            }
            with mock.patch.object(auto_integrator, "_record_merge_integration_receipt") as mock_record:
                result = auto_integrator.integrate_candidate(
                    candidate,
                    auto_integrator.Settings(
                        status_identity_sha256="d" * 64,
                        command_runtime_sha="b" * 40,
                    ),
                    runner,
                    status_root=status_root,
                    execute=True,
                    gate=approved_gate(),
                    config=valid_false_config,
                )
            self.assertEqual(result.action, "waiting")
            self.assertFalse(any("repos/ajoe734/pantheon/pulls/44/merge" in " ".join(cmd) for cmd in runner.commands))
            mock_record.assert_not_called()


def green_ep_pr(number: int = 99, *, task_id: str = "FE-001") -> dict[str, Any]:
    return {
        "number": number,
        "title": "FE Task PR",
        "url": f"https://github.com/ajoe734/execute-plans/pull/{number}",
        "headRefName": f"task/{task_id}",
        "headRefOid": APPROVED_HEAD,
        "baseRefName": "dev",
        "isDraft": False,
        "autoMergeRequest": None,
        "state": "OPEN",
        "mergeStateStatus": "CLEAN",
        "reviewDecision": "APPROVED",
        "commits": [{"oid": APPROVED_HEAD, "committedDate": "2026-06-12T00:30:00Z"}],
        "statusCheckRollup": [
            {"name": "Commit trailers", "conclusion": "SUCCESS", "status": "COMPLETED"},
            {"name": "Frontend tests", "state": "SUCCESS"},
            {"name": "Pantheon canonical review gate", "state": "SUCCESS"},
        ],
    }


class CrossRepoIntegrationTests(unittest.TestCase):
    def test_candidate_derives_execute_plans_scope_from_target_repo_and_artifacts(self) -> None:
        state = {
            "tasks": [
                {
                    "id": "FE-001",
                    "title": "FE task",
                    "status": "review_approved",
                    "owner": "Codex",
                    "reviewer": "Claude",
                    "target_repo": "execute_plans",
                    "artifacts": ["execute-plans/src/App.tsx"],
                },
                {
                    "id": "PANTHEON-001",
                    "title": "Pantheon task",
                    "status": "review_approved",
                    "owner": "Codex",
                    "reviewer": "Claude",
                    "artifacts": ["services/telemetry/main.py"],
                },
            ]
        }
        candidates = auto_integrator.integration_candidates(state)
        self.assertEqual(len(candidates), 2)
        fe_cand = candidates[0]
        self.assertEqual(fe_cand.task_id, "FE-001")
        self.assertEqual(fe_cand.repository_id, "execute_plans")
        self.assertEqual(fe_cand.repository_slug, "ajoe734/execute-plans")
        self.assertEqual(fe_cand.target_branch, "dev")
        self.assertIsNone(fe_cand.scope_error)

        pan_cand = candidates[1]
        self.assertEqual(pan_cand.task_id, "PANTHEON-001")
        self.assertEqual(pan_cand.repository_id, "pantheon")
        self.assertEqual(pan_cand.repository_slug, "ajoe734/pantheon")
        self.assertEqual(pan_cand.target_branch, "dev")
        self.assertIsNone(pan_cand.scope_error)

    def test_candidate_captures_scope_error_for_invalid_target_repo(self) -> None:
        state = {
            "tasks": [
                {
                    "id": "BAD-001",
                    "title": "Bad target repo",
                    "status": "review_approved",
                    "owner": "Codex",
                    "reviewer": "Claude",
                    "target_repo": "nonexistent_repo",
                }
            ]
        }
        candidates = auto_integrator.integration_candidates(state)
        self.assertEqual(len(candidates), 1)
        self.assertIsNotNone(candidates[0].scope_error)
        self.assertIn("unrecognized target_repo", candidates[0].scope_error or "")

    def test_candidate_captures_scope_error_for_conflicting_multi_repo_artifacts(self) -> None:
        state = {
            "tasks": [
                {
                    "id": "MULTI-001",
                    "title": "Multi repo artifacts",
                    "status": "review_approved",
                    "owner": "Codex",
                    "reviewer": "Claude",
                    "artifacts": ["execute-plans/src/a.ts", "lean-platform/b.py"],
                }
            ]
        }
        candidates = auto_integrator.integration_candidates(state)
        self.assertEqual(len(candidates), 1)
        self.assertIsNotNone(candidates[0].scope_error)
        self.assertIn("multiple non-Pantheon repositories", candidates[0].scope_error or "")

    def test_execute_plans_dry_run_would_merge(self) -> None:
        ep_root = Path("/fake/execute-plans")
        candidate = auto_integrator.TaskCandidate(
            task_id="FE-001",
            title="FE Task",
            owner="Codex",
            reviewer="Claude",
            branch="task/FE-001",
            repository_id="execute_plans",
            repository_slug="ajoe734/execute-plans",
            repository_root=ep_root,
            target_branch="dev",
        )
        pr = green_ep_pr(number=99, task_id="FE-001")
        runner = FakeRunner(pr=pr)
        gate = approved_gate(task_id="FE-001", pr_number=99)

        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(smoke_commands=("npm test",)),
            runner,
            execute=False,
            gate=gate,
        )

        self.assertEqual(result.action, "would_merge")
        self.assertTrue(result.dry_run)
        self.assertEqual(result.pr_number, 99)
        self.assertIn("would merge", result.detail)
        self.assertFalse(any(cmd[:3] == ["gh", "pr", "merge"] for cmd in runner.commands))
        self.assertTrue(any(cmd[:3] == ["gh", "pr", "list"] for cmd in runner.commands))

    def test_execute_plans_execute_merges_in_target_repository(self) -> None:
        ep_root = Path("/fake/execute-plans")
        candidate = auto_integrator.TaskCandidate(
            task_id="FE-001",
            title="FE Task",
            owner="Codex",
            reviewer="Claude",
            branch="task/FE-001",
            repository_id="execute_plans",
            repository_slug="ajoe734/execute-plans",
            repository_root=ep_root,
            target_branch="dev",
        )
        pr = green_ep_pr(number=99, task_id="FE-001")
        runner = FakeRunner(pr=pr)
        gate = approved_gate(task_id="FE-001", pr_number=99)

        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(smoke_commands=("npm test",)),
            runner,
            execute=True,
            gate=gate,
        )

        self.assertEqual(result.action, "merged")
        self.assertFalse(result.dry_run)
        self.assertEqual(result.pr_number, 99)
        self.assertIn("Merged the reviewer-approved head", result.detail)
        self.assertIn("into dev", result.detail)
        self.assertTrue(
            any(
                cmd[:4] == ["gh", "api", "--method", "PUT"]
                and "repos/ajoe734/execute-plans/pulls/99/merge" in cmd
                and f"sha={APPROVED_HEAD}" in cmd
                for cmd in runner.commands
            )
        )

    def test_execute_plans_already_merged_pr_reconciles(self) -> None:
        ep_root = Path("/fake/execute-plans")
        candidate = auto_integrator.TaskCandidate(
            task_id="FE-001",
            title="FE Task",
            owner="Codex",
            reviewer="Claude",
            branch="task/FE-001",
            repository_id="execute_plans",
            repository_slug="ajoe734/execute-plans",
            repository_root=ep_root,
            target_branch="dev",
        )
        pr = green_ep_pr(number=99, task_id="FE-001")
        pr["state"] = "MERGED"
        pr["mergeCommit"] = {"oid": "merge999"}
        pr["mergedAt"] = "2026-06-12T01:01:07Z"
        runner = FakeRunner(pr=None, merged_pr=pr)
        gate = approved_gate(task_id="FE-001", pr_number=99)

        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=True,
            gate=gate,
        )

        self.assertEqual(result.action, "already_merged")
        self.assertEqual(result.pr_number, 99)
        self.assertIn("already merged into dev", result.detail)
        self.assertIn(["git", "merge-base", "--is-ancestor", "merge999", "origin/dev"], runner.commands)
        self.assertFalse(any(cmd[:3] == ["gh", "pr", "merge"] for cmd in runner.commands))

    def test_wrong_repository_slug_in_pr_fails_closed(self) -> None:
        ep_root = Path("/fake/execute-plans")
        candidate = auto_integrator.TaskCandidate(
            task_id="FE-001",
            title="FE Task",
            owner="Codex",
            reviewer="Claude",
            branch="task/FE-001",
            repository_id="execute_plans",
            repository_slug="ajoe734/execute-plans",
            repository_root=ep_root,
            target_branch="dev",
        )
        # PR is from pantheon instead of execute-plans
        pr = green_pr(number=44, task_id="FE-001")
        pr["url"] = "https://github.com/ajoe734/pantheon/pull/44"
        runner = FakeRunner(pr=pr)
        gate = approved_gate(task_id="FE-001", pr_number=44)

        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=True,
            gate=gate,
        )

        self.assertEqual(result.action, "blocked")
        self.assertIn("repository-mismatch", result.detail)
        self.assertFalse(any(cmd[:3] == ["gh", "pr", "merge"] for cmd in runner.commands))

    def test_pantheon_task_rejects_execute_plans_pr(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Backend Task",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
            repository_id="pantheon",
            repository_slug="ajoe734/pantheon",
            repository_root=REPO_ROOT,
            target_branch="dev",
        )
        # PR is from execute-plans instead of pantheon
        pr = green_ep_pr(number=99, task_id="ABC-001")
        runner = FakeRunner(pr=pr)
        gate = approved_gate(task_id="ABC-001", pr_number=99)

        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=True,
            gate=gate,
        )

        self.assertEqual(result.action, "blocked")
        self.assertIn("repository-mismatch", result.detail)
        self.assertFalse(any(cmd[:3] == ["gh", "pr", "merge"] for cmd in runner.commands))

    def test_invalid_scope_error_blocks_and_opens_unblock_task(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="BAD-001",
            title="Bad scope",
            owner="Codex",
            reviewer="Claude",
            branch="task/BAD-001",
            scope_error="Task BAD-001 specifies unrecognized target_repo: 'unknown'",
        )
        runner = FakeRunner(pr=green_pr())
        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=True,
        )
        self.assertEqual(result.action, "blocked")
        self.assertIn("unrecognized target_repo", result.detail)
        self.assertIsNone(result.unblock_task_id)

    def test_execute_plans_exact_head_mismatch_fails_closed(self) -> None:
        ep_root = Path("/fake/execute-plans")
        candidate = auto_integrator.TaskCandidate(
            task_id="FE-001",
            title="FE Task",
            owner="Codex",
            reviewer="Claude",
            branch="task/FE-001",
            repository_id="execute_plans",
            repository_slug="ajoe734/execute-plans",
            repository_root=ep_root,
            target_branch="dev",
        )
        pr = green_ep_pr(number=99, task_id="FE-001")
        pr["headRefOid"] = "e" * 40
        runner = FakeRunner(pr=pr)
        gate = approved_gate(task_id="FE-001", pr_number=99)

        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=True,
            gate=gate,
        )

    def test_pantheon_status_root_resolves_execute_plans_path_authority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            coordination_root = tmp_path / "coordination-root"
            coordination_root.mkdir()
            config = {
                "paths": {"status_file": str(coordination_root / "ai-status.json")},
                "coordination": {
                    "repositories": {
                        "execute_plans": {"local_path": "../code/execute-plans"}
                    }
                },
            }
            state = {
                "tasks": [
                    {
                        "id": "FE-001",
                        "title": "FE Task",
                        "status": "review_approved",
                        "owner": "Codex",
                        "reviewer": "Claude",
                        "target_repo": "execute_plans",
                        "artifacts": ["execute-plans/src/App.tsx"],
                    }
                ]
            }
            candidates = auto_integrator.integration_candidates(
                state, config=config, status_root=coordination_root
            )
            self.assertEqual(len(candidates), 1)
            expected_root = (coordination_root / "../code/execute-plans").resolve()
            self.assertEqual(candidates[0].repository_root, expected_root)
            self.assertIsNone(candidates[0].scope_error)

    def test_missing_repository_checkout_fails_closed(self) -> None:
        missing_root = Path("/nonexistent/custom/path/to/execute-plans")
        candidate = auto_integrator.TaskCandidate(
            task_id="FE-001",
            title="FE Task",
            owner="Codex",
            reviewer="Claude",
            branch="task/FE-001",
            repository_id="execute_plans",
            repository_slug="ajoe734/execute-plans",
            repository_root=missing_root,
            target_branch="dev",
        )
        runner = FakeRunner(check_filesystem_paths=True)
        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=True,
        )
        self.assertEqual(result.action, "blocked")
        self.assertIn("does not exist", result.detail)
        self.assertIsNone(result.unblock_task_id)

    def test_invalid_git_repository_fails_closed(self) -> None:
        ep_root = Path("/fake/execute-plans")
        candidate = auto_integrator.TaskCandidate(
            task_id="FE-001",
            title="FE Task",
            owner="Codex",
            reviewer="Claude",
            branch="task/FE-001",
            repository_id="execute_plans",
            repository_slug="ajoe734/execute-plans",
            repository_root=ep_root,
            target_branch="dev",
        )
        runner = FakeRunner(git_toplevel_returncode=1)
        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=True,
        )
        self.assertEqual(result.action, "blocked")
        self.assertIn("is not a git repository", result.detail)
        self.assertIsNone(result.unblock_task_id)

    def test_missing_git_common_dir_fails_closed(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="FE-001",
            title="FE Task",
            owner="Codex",
            reviewer="Claude",
            branch="task/FE-001",
            repository_id="execute_plans",
            repository_slug="ajoe734/execute-plans",
            repository_root=Path("/fake/execute-plans"),
            target_branch="dev",
        )
        runner = FakeRunner(git_common_dir_returncode=1)

        error = auto_integrator.preflight_repository(
            candidate, runner, candidate.repository_root
        )

        self.assertIsNotNone(error)
        self.assertEqual(error[0], "invalid-git-common-dir")
        self.assertFalse(any(command[:3] == ["gh", "pr", "list"] for command in runner.commands))

    def test_dirty_repository_checkout_fails_closed(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="FE-001",
            title="FE Task",
            owner="Codex",
            reviewer="Claude",
            branch="task/FE-001",
            repository_id="execute_plans",
            repository_slug="ajoe734/execute-plans",
            repository_root=Path("/fake/execute-plans"),
            target_branch="dev",
        )
        runner = FakeRunner(git_status_output=" M src/App.tsx\n")

        error = auto_integrator.preflight_repository(
            candidate, runner, candidate.repository_root
        )

        self.assertIsNotNone(error)
        self.assertEqual(error[0], "dirty-repository-checkout")
        self.assertIn("src/App.tsx", error[1])

    def test_unwritable_checkout_and_git_common_dir_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            repo = Path(tmp_dir) / "execute-plans"
            subprocess.run(
                ["git", "init", "-b", "dev", str(repo)],
                check=True,
                capture_output=True,
            )
            candidate = auto_integrator.TaskCandidate(
                task_id="FE-001",
                title="FE Task",
                owner="Codex",
                reviewer="Claude",
                branch="task/FE-001",
                repository_id="execute_plans",
                repository_slug="ajoe734/execute-plans",
                repository_root=repo,
                target_branch="dev",
            )
            runner = FakeRunner(check_filesystem_paths=True)

            with mock.patch.object(
                auto_integrator,
                "_directory_is_writable",
                side_effect=lambda path: path != repo,
            ):
                checkout_error = auto_integrator.preflight_repository(
                    candidate, runner, repo
                )
            self.assertIsNotNone(checkout_error)
            self.assertEqual(checkout_error[0], "repository-checkout-not-writable")

            git_common_dir = (repo / ".git").resolve()
            with mock.patch.object(
                auto_integrator,
                "_directory_is_writable",
                side_effect=lambda path: path.resolve() != git_common_dir,
            ):
                common_error = auto_integrator.preflight_repository(
                    candidate, runner, repo
                )
            self.assertIsNotNone(common_error)
            self.assertEqual(common_error[0], "git-common-dir-not-writable")

    def test_mismatched_origin_remote_fails_closed(self) -> None:
        ep_root = Path("/fake/execute-plans")
        candidate = auto_integrator.TaskCandidate(
            task_id="FE-001",
            title="FE Task",
            owner="Codex",
            reviewer="Claude",
            branch="task/FE-001",
            repository_id="execute_plans",
            repository_slug="ajoe734/execute-plans",
            repository_root=ep_root,
            target_branch="dev",
        )
        runner = FakeRunner(origin_remote_slug="ajoe734/other-repo")
        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=True,
        )
        self.assertEqual(result.action, "blocked")
        self.assertIn("repository origin remote mismatch", result.detail)
        self.assertIsNone(result.unblock_task_id)

    def test_command_runner_handles_oserror_cleanly(self) -> None:
        runner = auto_integrator.CommandRunner()
        nonexistent = Path("/nonexistent/directory/path/for/test")

        res = runner.run(["git", "status"], cwd=nonexistent, check=False)
        self.assertEqual(res.returncode, 127)
        self.assertIn("No such file or directory", res.stderr)

        with self.assertRaises(auto_integrator.CommandFailure) as ctx:
            runner.run(["git", "status"], cwd=nonexistent, check=True)
        self.assertEqual(ctx.exception.returncode, 127)

    def test_real_filesystem_execute_plans_candidate_preflights_and_merges(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            ep_dir = Path(tmp_dir) / "execute-plans"
            ep_dir.mkdir()
            subprocess.run(["git", "init", "-b", "dev", str(ep_dir)], check=True, capture_output=True)
            subprocess.run(
                ["git", "remote", "add", "origin", "https://github.com/ajoe734/execute-plans.git"],
                cwd=ep_dir,
                check=True,
                capture_output=True,
            )
            candidate = auto_integrator.TaskCandidate(
                task_id="FE-001",
                title="FE Task",
                owner="Codex",
                reviewer="Claude",
                branch="task/FE-001",
                repository_id="execute_plans",
                repository_slug="ajoe734/execute-plans",
                repository_root=ep_dir,
                target_branch="dev",
            )
            pr = green_ep_pr(number=99, task_id="FE-001")
            runner = FakeRunner(pr=pr, check_filesystem_paths=True)
            gate = approved_gate(task_id="FE-001", pr_number=99)

            result = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(smoke_commands=("true",)),
                runner,
                execute=True,
                gate=gate,
            )
            self.assertEqual(result.action, "merged")
            self.assertEqual(result.pr_number, 99)

    def test_non_absolute_repository_root_fails_closed(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="FE-001",
            title="FE Task",
            owner="Codex",
            reviewer="Claude",
            branch="task/FE-001",
            repository_id="execute_plans",
            repository_slug="ajoe734/execute-plans",
            repository_root=Path("relative/path/to/execute-plans"),
            target_branch="dev",
        )
        runner = FakeRunner()
        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=True,
        )
        self.assertEqual(result.action, "blocked")
        self.assertIn("must be an absolute path", result.detail)
        self.assertIsNone(result.unblock_task_id)

    def test_missing_repository_slug_fails_closed(self) -> None:
        ep_root = Path("/fake/execute-plans")
        candidate = auto_integrator.TaskCandidate(
            task_id="FE-001",
            title="FE Task",
            owner="Codex",
            reviewer="Claude",
            branch="task/FE-001",
            repository_id="execute_plans",
            repository_slug="",
            repository_root=ep_root,
            target_branch="dev",
        )
        runner = FakeRunner()
        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=True,
        )
        self.assertEqual(result.action, "blocked")
        self.assertIn("has no configured GitHub slug", result.detail)
        self.assertIsNone(result.unblock_task_id)

    def test_origin_remote_command_failure_fails_closed(self) -> None:
        ep_root = Path("/fake/execute-plans")
        candidate = auto_integrator.TaskCandidate(
            task_id="FE-001",
            title="FE Task",
            owner="Codex",
            reviewer="Claude",
            branch="task/FE-001",
            repository_id="execute_plans",
            repository_slug="ajoe734/execute-plans",
            repository_root=ep_root,
            target_branch="dev",
        )
        runner = FakeRunner(origin_remote_returncode=1)
        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=True,
        )
        self.assertEqual(result.action, "blocked")
        self.assertIn("origin remote is unavailable", result.detail)
        self.assertIsNone(result.unblock_task_id)

    def test_pr_lookup_failure_fails_closed_without_crashing(self) -> None:
        ep_root = Path("/fake/execute-plans")
        candidate = auto_integrator.TaskCandidate(
            task_id="FE-001",
            title="FE Task",
            owner="Codex",
            reviewer="Claude",
            branch="task/FE-001",
            repository_id="execute_plans",
            repository_slug="ajoe734/execute-plans",
            repository_root=ep_root,
            target_branch="dev",
        )
        runner = FakeRunner()
        with mock.patch.object(
            auto_integrator,
            "fetch_pr_for_task",
            side_effect=auto_integrator.CommandFailure(["gh", "pr", "list"], 1, "network timeout"),
        ):
            result = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(),
                runner,
                execute=True,
            )
        self.assertEqual(result.action, "blocked")
        self.assertIn("Failed to inspect PR", result.detail)
        self.assertIsNone(result.unblock_task_id)


class BoundHeadBranchPrLookupTests(unittest.TestCase):
    """PR lookup queries only the bound head branch and then the exact task branch."""

    def _candidate(self, raw_task: Mapping[str, Any] | None = None) -> auto_integrator.TaskCandidate:
        return auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
            repository_root=Path("/worker/source/pantheon"),
            raw_task=dict(raw_task or {}),
        )

    def _runner(self, rows_by_state: Mapping[str, list[dict[str, Any]]]):
        class Runner(FakeRunner):
            def run(self, args, **kwargs):  # type: ignore[override]
                command = [str(arg) for arg in args]
                if command[:3] == ["gh", "pr", "list"]:
                    self.commands.append(command)
                    if "--head" in command and command[command.index("--head") + 1] == "task/ABC-001":
                        return completed(command, stdout="[]")
                    state = command[command.index("--state") + 1]
                    head = command[command.index("--head") + 1] if "--head" in command else None
                    rows = [
                        {"number": r["number"]}
                        for r in rows_by_state.get(state, [])
                        if head is None or r["headRefName"] == head
                    ]
                    return completed(command, stdout=auto_integrator.json.dumps(rows))
                return super().run(args, **kwargs)

        runner = Runner(
            pr={"number": 7, "headRefName": "task/ABC-001-v2"},
            merged_pr={"number": 8, "headRefName": "task/ABC-001-v3"},
        )
        return runner

    def _listed_heads(self, runner: Any) -> list[str]:
        return [command[command.index("--head") + 1] for command in runner.commands if command[:3] == ["gh", "pr", "list"]]

    def test_open_versioned_pr_discovered(self) -> None:
        runner = self._runner({"open": [
            {"number": 7, "headRefName": "task/ABC-001-v2"},
            {"number": 9, "headRefName": "task/ABC-001-extra"},
        ]})
        pr = auto_integrator.fetch_pr_for_task(
            self._candidate(raw_task={"review_binding": {"head_branch": "task/ABC-001-v2"}}),
            auto_integrator.Settings(),
            runner,
        )
        self.assertEqual(pr["number"], 7)
        self.assertEqual(self._listed_heads(runner), ["task/ABC-001-v2"])

    def test_merged_versioned_pr_discovered_for_recovery(self) -> None:
        runner = self._runner({"merged": [{"number": 8, "headRefName": "task/ABC-001-v3"}]})
        pr = auto_integrator.fetch_pr_for_task(
            self._candidate(raw_task={"delivery_binding": {"head_branch": "task/ABC-001-v3"}}),
            auto_integrator.Settings(),
            runner,
            state="merged",
        )
        self.assertEqual(pr["number"], 8)
        self.assertEqual(self._listed_heads(runner), ["task/ABC-001-v3"])

    def test_unbound_versioned_pr_is_not_probed(self) -> None:
        for state in ("open", "merged"):
            runner = self._runner({state: [{"number": 7, "headRefName": "task/ABC-001-v2"}]})
            candidate = self._candidate()
            pr = auto_integrator.fetch_pr_for_task(
                candidate, auto_integrator.Settings(), runner, state=state
            )
            self.assertIsNone(pr)
            self.assertEqual(self._listed_heads(runner), ["task/ABC-001"])


class TwoTaskFakeRunner(FakeRunner):
    """FakeRunner keyed by task branch instead of a single PR.

    Used to prove OPS-AUTO-INTEGRATOR-THROUGHPUT-001 acceptance 3: within one
    run, a second candidate's PR must be evaluated against the live dev head
    the first candidate's merge just produced, not a snapshot taken before
    that merge. A real merge PUT for one branch marks every other still-open
    branch's cached PR as `mergeStateStatus=BEHIND`, mirroring what GitHub
    reports once dev has moved past a PR's merge base.
    """

    def __init__(self, prs_by_branch: Mapping[str, Mapping[str, Any]]) -> None:
        super().__init__()
        self.prs_by_branch: dict[str, dict[str, Any]] = {
            branch: dict(pr) for branch, pr in prs_by_branch.items()
        }

    def _pr_by_number(self, number: str) -> dict[str, Any] | None:
        for pr in self.prs_by_branch.values():
            if str(pr.get("number")) == number:
                return pr
        return None

    def _effective_branch_ci_runs(self) -> list[dict[str, Any]]:
        if self.branch_ci_runs is not None:
            return list(self.branch_ci_runs) + list(self._dispatched_branch_ci_runs)
        if self._dispatched_branch_ci_runs:
            return list(self._dispatched_branch_ci_runs)
        synthesized: list[dict[str, Any]] = []
        original_pr = self.pr
        try:
            for pr in self.prs_by_branch.values():
                self.pr = pr
                synthesized.extend(super()._effective_branch_ci_runs())
        finally:
            self.pr = original_pr
        return synthesized

    def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path = auto_integrator.ROOT,
        check: bool = True,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ):
        command = [str(arg) for arg in args]
        joined = " ".join(command)
        if command[:3] == ["gh", "pr", "list"]:
            self.commands.append(command)
            branch = command[command.index("--head") + 1]
            state = command[command.index("--state") + 1]
            pr = self.prs_by_branch.get(branch)
            if pr is None:
                return completed(command, stdout="[]")
            is_merged = str(pr.get("state") or "").upper() == "MERGED"
            if (state == "open") == is_merged:
                return completed(command, stdout="[]")
            return completed(command, stdout=json.dumps([{"number": pr["number"]}]))
        if command[:3] == ["gh", "pr", "view"]:
            self.commands.append(command)
            pr = self._pr_by_number(command[3])
            return completed(command, stdout=json.dumps(pr) if pr is not None else "{}")
        if (
            command[:4] == ["gh", "api", "--method", "PUT"]
            and "/pulls/" in joined
            and "/merge" in joined
        ):
            self.commands.append(command)
            number = joined.split("/pulls/", 1)[1].split("/merge", 1)[0]
            pr = self._pr_by_number(number)
            if pr is None:
                return completed(command, stdout=json.dumps({"merged": False, "message": "not found"}))
            pr["state"] = "MERGED"
            pr["mergedAt"] = "2026-06-12T01:01:07Z"
            pr["mergeCommit"] = {"oid": f"merge{number}"}
            for other_branch, other in self.prs_by_branch.items():
                if other is pr:
                    continue
                if str(other.get("state") or "").upper() != "MERGED":
                    other["mergeStateStatus"] = "BEHIND"
            return completed(
                command,
                stdout=json.dumps({"merged": True, "sha": f"merge{number}", "message": "merged"}),
            )
        return super().run(args, cwd=cwd, check=check, env=env, timeout=timeout)


class MultiTaskPerRunOrderingTests(unittest.TestCase):
    """OPS-AUTO-INTEGRATOR-THROUGHPUT-001 acceptance 3.

    A run that processes more than one task per pass must revalidate each
    later candidate against the live dev head the earlier candidate's merge
    produced, and must skip and report -- never force-merge -- a candidate
    that has gone BEHIND as a result.
    """

    def _two_task_gate(self) -> auto_integrator.ReviewGate:
        return auto_integrator.ReviewGate(
            state={
                "tasks": [
                    {
                        "id": "THRU-101",
                        "title": "Ready first",
                        "status": "review_approved",
                        "owner": "Codex",
                        "reviewer": "Claude",
                    },
                    {
                        "id": "THRU-102",
                        "title": "Ready second",
                        "status": "review_approved",
                        "owner": "Codex",
                        "reviewer": "Claude",
                    },
                ]
            },
            events=[
                {
                    "ts": "2026-06-12T00:45:00Z",
                    "agent": "Claude",
                    "type": "review_approved",
                    "task_id": "THRU-101",
                    "message": "Independent review approved.",
                    "review_binding": {
                        "pr": 301,
                        "head_sha": APPROVED_HEAD,
                        "head_branch": "task/THRU-101",
                        "base": "dev",
                    },
                },
                {
                    "ts": "2026-06-12T00:46:00Z",
                    "agent": "Claude",
                    "type": "review_approved",
                    "task_id": "THRU-102",
                    "message": "Independent review approved.",
                    "review_binding": {
                        "pr": 302,
                        "head_sha": APPROVED_HEAD,
                        "head_branch": "task/THRU-102",
                        "base": "dev",
                    },
                },
            ],
        )

    def test_second_candidate_is_revalidated_against_dev_head_first_merge_produced(
        self,
    ) -> None:
        pr_one = green_pr(number=301, task_id="THRU-101")
        pr_two = green_pr(number=302, task_id="THRU-102")
        runner = TwoTaskFakeRunner({"task/THRU-101": pr_one, "task/THRU-102": pr_two})
        gate = self._two_task_gate()
        settings = auto_integrator.Settings(smoke_commands=("true",))
        candidate_one = auto_integrator.TaskCandidate(
            task_id="THRU-101",
            title="Ready first",
            owner="Codex",
            reviewer="Claude",
            branch="task/THRU-101",
        )
        candidate_two = auto_integrator.TaskCandidate(
            task_id="THRU-102",
            title="Ready second",
            owner="Codex",
            reviewer="Claude",
            branch="task/THRU-102",
        )

        first_result = auto_integrator.integrate_candidate(
            candidate_one,
            settings,
            runner,
            execute=True,
            open_unblock=False,
            gate=gate,
        )
        self.assertEqual(first_result.action, "merged")
        self.assertEqual(
            runner.prs_by_branch["task/THRU-102"]["mergeStateStatus"], "BEHIND"
        )

        second_result = auto_integrator.integrate_candidate(
            candidate_two,
            settings,
            runner,
            execute=True,
            open_unblock=False,
            gate=gate,
        )

        self.assertEqual(second_result.action, "waiting")
        self.assertIn("mergeStateStatus=BEHIND", second_result.detail)
        self.assertFalse(
            any(
                command[:4] == ["gh", "api", "--method", "PUT"]
                and command[4].endswith("/pulls/302/merge")
                for command in runner.commands
            )
        )


class BlockedWithInflightCheckTests(unittest.TestCase):
    """OPS-BLOCKED-INFLIGHT-20261107: PR #949 shape (duplicate-named runs)."""

    @staticmethod
    def _run_item(started: str, status: str, conclusion: str) -> dict[str, Any]:
        return {
            "__typename": "CheckRun",
            "name": "Component merge gate",
            "workflowName": "Branch CI Gate",
            "status": status,
            "conclusion": conclusion,
            "startedAt": started,
        }

    def _integrate(self, rollup: list[dict[str, Any]]):
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
            raw_task={
                "generation": 7,
                "delivery_binding": {"pr": 44, "head_sha": APPROVED_HEAD},
            },
        )
        pr = green_pr()
        pr["mergeStateStatus"] = "BLOCKED"
        pr["statusCheckRollup"] = [*pr["statusCheckRollup"], *rollup]
        with tempfile.TemporaryDirectory() as tmp_dir, mock.patch.dict(
            os.environ, {}, clear=True
        ):
            status_root = Path(tmp_dir)
            result = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(
                    status_identity_sha256="d" * 64,
                    command_runtime_sha="b" * 40,
                ),
                FakeRunner(pr=pr),
                status_root=status_root,
                execute=True,
                gate=approved_gate(),
            )
            requests = [
                json.loads(path.read_text(encoding="utf-8"))
                for path in (status_root / auto_integrator.UNBLOCK_REQUEST_INBOX).glob("*.json")
            ]
        return result, requests

    def test_blocked_with_earlier_started_run_in_progress_waits(self) -> None:
        result, requests = self._integrate(
            [
                self._run_item("2026-11-06T13:09:44Z", "IN_PROGRESS", ""),
                self._run_item("2026-11-06T13:10:06Z", "COMPLETED", "SUCCESS"),
            ]
        )
        self.assertEqual(result.action, "waiting")
        self.assertIsNone(result.unblock_task_id)
        self.assertEqual(requests, [])
        self.assertIn("Component merge gate", result.detail)

    def test_blocked_with_all_checks_complete_still_opens_unblock(self) -> None:
        result, requests = self._integrate(
            [
                self._run_item("2026-11-06T13:09:44Z", "COMPLETED", "SUCCESS"),
                self._run_item("2026-11-06T13:10:06Z", "COMPLETED", "SUCCESS"),
            ]
        )
        self.assertEqual(result.action, "blocked")
        self.assertEqual(len(requests), 1)
        self.assertEqual(
            requests[0]["reason"],
            "merge-state-blocked",
        )


class BehindReturnToOwnerTests(unittest.TestCase):
    """An approved, green, clean-trial-merge PR that is BEHIND goes back to its owner."""

    def _candidates(self, extra_raw: Mapping[str, Any] | None = None):
        out = []
        for index, task_id in enumerate(("THRU-101", "THRU-102"), start=1):
            raw = {
                "generation": 1,
                "delivery_binding": {"pr": 300 + index, "head_sha": APPROVED_HEAD},
            }
            if task_id == "THRU-101" and extra_raw:
                raw.update(extra_raw)
            out.append(
                auto_integrator.TaskCandidate(
                    task_id=task_id,
                    title=task_id,
                    owner="Codex",
                    reviewer="Claude",
                    branch=f"task/{task_id}",
                    repository_slug="ajoe734/pantheon",
                    raw_task=raw,
                )
            )
        return out

    def _gate(self) -> auto_integrator.ReviewGate:
        # THRU-102 is approved EARLIER than THRU-101 although it is listed
        # second, so ordering must follow approval time, not row order.
        events = []
        for task_id, number, ts in (
            ("THRU-101", 301, "2026-06-12T00:46:00Z"),
            ("THRU-102", 302, "2026-06-12T00:45:00Z"),
        ):
            events.append(
                {
                    "ts": ts,
                    "agent": "Claude",
                    "type": "review_approved",
                    "task_id": task_id,
                    "message": "Independent review approved.",
                    "review_binding": {
                        "pr": number,
                        "head_sha": APPROVED_HEAD,
                        "head_branch": f"task/{task_id}",
                        "base": "dev",
                    },
                }
            )
        return auto_integrator.ReviewGate(
            state={
                "tasks": [
                    {"id": t, "title": t, "status": "review_approved",
                     "owner": "Codex", "reviewer": "Claude"}
                    for t in ("THRU-101", "THRU-102")
                ]
            },
            events=events,
        )

    def _run(self, *, merge_state="BEHIND", ephemeral_merge_returncode=0, extra_raw=None):
        prs = {}
        for task_id, number in (("THRU-101", 301), ("THRU-102", 302)):
            pr = green_pr(number=number, task_id=task_id)
            pr["mergeStateStatus"] = merge_state
            prs[f"task/{task_id}"] = pr
        runner = TwoTaskFakeRunner(prs)
        runner.merge_base_returncode = 1
        runner.ephemeral_merge_returncode = ephemeral_merge_returncode
        settings = auto_integrator.Settings(
            smoke_commands=("true",),
            status_identity_sha256="d" * 64,
            command_runtime_sha="b" * 40,
        )
        candidates = self._candidates(extra_raw)
        gate = self._gate()
        results = [
            auto_integrator.integrate_candidate(
                c, settings, runner, execute=False, open_unblock=False, gate=gate
            )
            for c in candidates
        ]
        return candidates, results, settings, runner

    def test_oldest_behind_routed_and_newer_queued(self) -> None:
        candidates, results, settings, runner = self._run()
        self.assertTrue(all(r.action == "waiting" and r.behind_route for r in results))
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auto_integrator.route_behind_results(
                candidates, results, settings, runner, root=root, execute=True
            )
            requests = list((root / auto_integrator.UNBLOCK_REQUEST_INBOX).glob("*.json"))
            self.assertEqual(len(requests), 1)
            payload = json.loads(requests[0].read_text())
            self.assertEqual(payload["source_task_id"], "THRU-102")
            self.assertEqual(payload["reason"], "exact-head-behind-base")
        by_id = {r.task_id: r for r in results}
        self.assertEqual(by_id["THRU-102"].action, "blocked")
        self.assertTrue(by_id["THRU-102"].unblock_task_id)
        self.assertEqual(by_id["THRU-101"].action, "waiting")
        self.assertIsNone(by_id["THRU-101"].unblock_task_id)
        self.assertIn("Queued behind", by_id["THRU-101"].detail)
        self.assertIn("THRU-102", by_id["THRU-101"].detail)
        # The approved head is never pushed or rewritten.
        self.assertFalse(any("push" in c for c in runner.commands))

    def test_repeated_pass_reuses_content_addressed_request(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            ids = []
            for _ in range(2):
                candidates, results, settings, runner = self._run()
                auto_integrator.route_behind_results(
                    candidates, results, settings, runner, root=root, execute=True
                )
                ids.append(next(r.unblock_task_id for r in results if r.unblock_task_id))
            self.assertEqual(ids[0], ids[1])
            self.assertEqual(
                len(list((root / auto_integrator.UNBLOCK_REQUEST_INBOX).glob("*.json"))), 1
            )

    def test_real_conflict_keeps_exact_head_merge_conflict_path(self) -> None:
        candidates, results, _settings, _runner = self._run(ephemeral_merge_returncode=1)
        for result in results:
            self.assertEqual(result.action, "blocked")
            self.assertIsNone(result.behind_route)

    def test_non_behind_states_keep_waiting_without_route(self) -> None:
        for state in ("BLOCKED", "DIRTY", "DRAFT"):
            with self.subTest(state=state):
                _c, results, _s, _r = self._run(merge_state=state)
                self.assertTrue(all(r.behind_route is None for r in results))

    def test_repair_of_repair_is_refused_and_waits_for_operator(self) -> None:
        candidates, results, settings, runner = self._run(
            extra_raw={"unblock_request": {"source_task_id": "X"}}
        )
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auto_integrator.route_behind_results(
                candidates, results, settings, runner, root=root, execute=True
            )
            requests = list((root / auto_integrator.UNBLOCK_REQUEST_INBOX).glob("*.json"))
            # THRU-101 is a repair and is excluded; the other one routes.
            self.assertEqual(len(requests), 1)
            self.assertEqual(json.loads(requests[0].read_text())["source_task_id"], "THRU-102")
        by_id = {r.task_id: r for r in results}
        self.assertEqual(by_id["THRU-101"].action, "waiting")
        self.assertIn("waiting for an operator", by_id["THRU-101"].detail)

    def test_one_outstanding_return_per_repo_blocks_second_until_first_merges_or_closes(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            candidates, results, settings, runner = self._run()
            auto_integrator.route_behind_results(
                candidates, results, settings, runner, root=root, execute=True
            )
            inbox = root / auto_integrator.UNBLOCK_REQUEST_INBOX
            requests = list(inbox.glob("*.json"))
            self.assertEqual(len(requests), 1)
            first_payload = json.loads(requests[0].read_text(encoding="utf-8"))
            self.assertEqual(first_payload["source_task_id"], "THRU-102")
            self.assertEqual(first_payload["reason"], "exact-head-behind-base")

            # Simulate supervisor materializing the reopen: receipt written,
            # THRU-102 is now in_progress (no longer a review_approved candidate),
            # while THRU-101 remains review_approved and BEHIND.
            receipt_dir = root / auto_integrator.unblock_contract.RECEIPT_ROOT / "processed"
            archive_dir = root / ".orchestrator/auto-integrator-unblock-archive/processed"
            receipt_dir.mkdir(parents=True)
            archive_dir.mkdir(parents=True)
            (receipt_dir / requests[0].name).write_text(
                json.dumps(
                    {
                        "schema": auto_integrator.unblock_contract.RECEIPT_SCHEMA,
                        "request_sha256": requests[0].stem,
                        "outcome": "processed",
                        "detail": "reopened source task",
                        "task_id": first_payload["unblock_task_id"],
                        "reason": "exact-head-behind-base",
                        "source_task_id": "THRU-102",
                        "source_task_generation": 1,
                        "repository_slug": "ajoe734/pantheon",
                        "pr": 302,
                        "head_sha": APPROVED_HEAD,
                    }
                ),
                encoding="utf-8",
            )
            requests[0].replace(archive_dir / requests[0].name)
            state_open = {
                "tasks": [
                    {
                        "id": "THRU-102",
                        "status": "in_progress",
                        "generation": 1,
                        "owner": "Codex",
                        "reviewer": "Claude",
                    },
                    {
                        "id": "THRU-101",
                        "status": "review_approved",
                        "generation": 1,
                        "owner": "Codex",
                        "reviewer": "Claude",
                    },
                ]
            }
            (root / "ai-status.json").write_text(
                json.dumps(state_open), encoding="utf-8"
            )

            pass2_candidates, pass2_results, _, _ = self._run()
            only_101_candidates = [c for c in pass2_candidates if c.task_id == "THRU-101"]
            only_101_results = [r for r in pass2_results if r.task_id == "THRU-101"]
            auto_integrator.route_behind_results(
                only_101_candidates,
                only_101_results,
                settings,
                runner,
                root=root,
                execute=True,
                state=state_open,
            )
            self.assertEqual(only_101_results[0].action, "waiting")
            self.assertIsNone(only_101_results[0].unblock_task_id)
            self.assertIn("Queued behind outstanding BEHIND return for THRU-102", only_101_results[0].detail)
            self.assertEqual(list(inbox.glob("*.json")), [])

            # Once THRU-102 finishes (`done` tasks leave `tasks`), THRU-101 may be returned.
            state_merged = {
                "tasks": [
                    {
                        "id": "THRU-101",
                        "status": "review_approved",
                        "generation": 1,
                        "owner": "Codex",
                        "reviewer": "Claude",
                    },
                ]
            }
            (root / "ai-status.json").write_text(
                json.dumps(state_merged), encoding="utf-8"
            )
            pass3_candidates, pass3_results, _, _ = self._run()
            only_101_candidates_3 = [c for c in pass3_candidates if c.task_id == "THRU-101"]
            only_101_results_3 = [r for r in pass3_results if r.task_id == "THRU-101"]
            auto_integrator.route_behind_results(
                only_101_candidates_3,
                only_101_results_3,
                settings,
                runner,
                root=root,
                execute=True,
                state=state_merged,
            )
            self.assertEqual(only_101_results_3[0].action, "blocked")
            self.assertIsNotNone(only_101_results_3[0].unblock_task_id)
            new_requests = list(inbox.glob("*.json"))
            self.assertEqual(len(new_requests), 1)
            second_payload = json.loads(new_requests[0].read_text(encoding="utf-8"))
            self.assertEqual(second_payload["source_task_id"], "THRU-101")
            self.assertEqual(second_payload["reason"], "exact-head-behind-base")

    def test_blocked_source_does_not_hold_behind_queue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            receipt_dir = root / auto_integrator.unblock_contract.RECEIPT_ROOT / "processed"
            receipt_dir.mkdir(parents=True)
            (receipt_dir / ("a" * 64 + ".json")).write_text(
                json.dumps(
                    {
                        "schema": auto_integrator.unblock_contract.RECEIPT_SCHEMA,
                        "request_sha256": "a" * 64,
                        "outcome": "processed",
                        "detail": "reopened source task",
                        "task_id": "OPS-AUTO-INTEGRATOR-UNBLOCK-THRU-102-PR302",
                        "reason": "exact-head-behind-base",
                        "source_task_id": "THRU-102",
                        "source_task_generation": 1,
                        "repository_slug": "ajoe734/pantheon",
                        "target_branch": "dev",
                        "pr": 302,
                        "head_sha": APPROVED_HEAD,
                    }
                ),
                encoding="utf-8",
            )
            for non_holding_status in ("blocked", "todo"):
                with self.subTest(status=non_holding_status):
                    inbox = root / auto_integrator.UNBLOCK_REQUEST_INBOX
                    if inbox.exists():
                        for existing in inbox.glob("*.json"):
                            existing.unlink()
                    state_non_holding = {
                        "tasks": [
                            {
                                "id": "THRU-102",
                                "status": non_holding_status,
                                "generation": 1,
                                "owner": "Codex",
                                "reviewer": "Claude",
                            },
                            {
                                "id": "THRU-101",
                                "status": "review_approved",
                                "generation": 1,
                                "owner": "Codex",
                                "reviewer": "Claude",
                            },
                        ]
                    }
                    candidates, results, settings, runner = self._run()
                    only_101_candidates = [c for c in candidates if c.task_id == "THRU-101"]
                    only_101_results = [r for r in results if r.task_id == "THRU-101"]
                    auto_integrator.route_behind_results(
                        only_101_candidates,
                        only_101_results,
                        settings,
                        runner,
                        root=root,
                        execute=True,
                        state=state_non_holding,
                    )
                    self.assertEqual(only_101_results[0].action, "blocked")
                    self.assertIsNotNone(only_101_results[0].unblock_task_id)
                    new_requests = list(inbox.glob("*.json"))
                    self.assertEqual(len(new_requests), 1)
                    payload = json.loads(new_requests[0].read_text(encoding="utf-8"))
                    self.assertEqual(payload["source_task_id"], "THRU-101")
                    self.assertEqual(payload["reason"], "exact-head-behind-base")


class AutoIntegratorProcessE2ETests(unittest.TestCase):
    def _run_child(self, body: str, *arguments: str) -> dict[str, Any]:
        environment = os.environ.copy()
        environment["PYTHONPATH"] = os.pathsep.join(
            [str(REPO_ROOT), environment.get("PYTHONPATH", "")]
        )
        result = subprocess.run(
            [sys.executable, "-c", body, *arguments],
            cwd=REPO_ROOT,
            env=environment,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(
            result.returncode,
            0,
            msg=f"stdout={result.stdout}\nstderr={result.stderr}",
        )
        return json.loads(result.stdout)

    def test_fresh_process_exact_merge_and_unknown_outcome_reconciliation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            canonical_state = root / "ai-status.json"
            canonical_state.write_text(
                json.dumps(approved_gate().state) + "\n", encoding="utf-8"
            )
            outcome = root / "github-outcome.json"

            merged = self._run_child(
                "import json,sys; from pathlib import Path; "
                "from scripts.git import auto_integrator as a; "
                "from scripts.git.test_auto_integrator import FakeRunner,approved_gate,green_pr; "
                "c=a.TaskCandidate(task_id='ABC-001',title='Ready',owner='Codex',reviewer='Claude',branch='task/ABC-001'); "
                "r=FakeRunner(pr=green_pr(number=44)); "
                "x=a.integrate_candidate(c,a.Settings(smoke_commands=('true',)),r,canonical_state_file=Path(sys.argv[1]),execute=True,open_unblock=False,gate=approved_gate()); "
                "print(json.dumps({'action':x.action,'commands':r.commands}))",
                str(canonical_state),
            )
            self.assertEqual(merged["action"], "merged")
            merge_commands = [
                command
                for command in merged["commands"]
                if command[:4] == ["gh", "api", "--method", "PUT"]
                and command[4].endswith("/pulls/44/merge")
            ]
            self.assertEqual(len(merge_commands), 1)
            self.assertIn("sha=" + "a" * 40, merge_commands[0])
            self.assertIn("merge_method=merge", merge_commands[0])

            timed_out = self._run_child(
                "import json,subprocess,sys; from pathlib import Path; "
                "from scripts.git import auto_integrator as a; "
                "from scripts.git.test_auto_integrator import FakeRunner,approved_gate,green_pr; "
                "out=Path(sys.argv[2]); "
                "exec('class TimeoutAfterServerMerge(FakeRunner):\\n"
                " def run(self,args,**kwargs):\\n"
                "  command=[str(v) for v in args]\\n"
                "  if command[:4]==[\\\"gh\\\",\\\"api\\\",\\\"--method\\\",\\\"PUT\\\"] and command[4].endswith(\\\"/pulls/44/merge\\\"):\\n"
                "   self.commands.append(command); out.write_text(json.dumps({\\\"merged\\\":True})); raise subprocess.TimeoutExpired(command,kwargs.get(\\\"timeout\\\") or 30)\\n"
                "  return super().run(args,**kwargs)'); "
                "c=a.TaskCandidate(task_id='ABC-001',title='Ready',owner='Codex',reviewer='Claude',branch='task/ABC-001'); "
                "r=TimeoutAfterServerMerge(pr=green_pr(number=44)); "
                "x=a.integrate_candidate(c,a.Settings(smoke_commands=('true',)),r,canonical_state_file=Path(sys.argv[1]),execute=True,open_unblock=False,gate=approved_gate()); "
                "print(json.dumps({'action':x.action,'detail':x.detail,'commands':r.commands}))",
                str(canonical_state),
                str(outcome),
            )
            self.assertEqual(timed_out["action"], "blocked")
            self.assertIn("outcome is unknown", timed_out["detail"])
            self.assertEqual(json.loads(outcome.read_text(encoding="utf-8")), {"merged": True})

            reconciled = self._run_child(
                "import json,sys; from pathlib import Path; "
                "from scripts.git import auto_integrator as a; "
                "from scripts.git.test_auto_integrator import FakeRunner,approved_gate,green_pr; "
                "p=green_pr(number=44); p.update({'state':'MERGED','mergedAt':'2026-08-29T00:00:00Z','mergeCommit':{'oid':'merge123'}}); "
                "c=a.TaskCandidate(task_id='ABC-001',title='Ready',owner='Codex',reviewer='Claude',branch='task/ABC-001'); "
                "r=FakeRunner(pr=None,merged_pr=p); "
                "x=a.integrate_candidate(c,a.Settings(smoke_commands=('true',)),r,canonical_state_file=Path(sys.argv[1]),execute=True,open_unblock=False,gate=approved_gate()); "
                "print(json.dumps({'action':x.action,'commands':r.commands}))",
                str(canonical_state),
            )
            self.assertEqual(reconciled["action"], "already_merged")
            self.assertFalse(
                any(
                    command[:4] == ["gh", "api", "--method", "PUT"]
                    and command[4].endswith("/pulls/44/merge")
                    for command in reconciled["commands"]
                )
            )


class IntegrationLockTests(unittest.TestCase):
    def test_existing_empty_lock_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            lock_path = Path(tmp_dir) / "auto-integrator.lock"
            lock_path.touch()
            with self.assertRaisesRegex(
                auto_integrator.IntegrationLockError, "metadata is empty"
            ):
                with auto_integrator.lock_file(lock_path):
                    self.fail("empty pre-existing lock was accepted")

    def test_first_publish_exposes_only_complete_locked_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            lock_path = Path(tmp_dir) / "auto-integrator.lock"
            real_link = os.link
            observed: list[dict[str, Any]] = []

            def observe_publish(source: object, destination: object) -> None:
                real_link(source, destination)
                observed.append(json.loads(lock_path.read_text(encoding="utf-8")))

            with mock.patch.object(auto_integrator.os, "link", side_effect=observe_publish):
                with auto_integrator.lock_file(lock_path):
                    pass

            self.assertEqual(len(observed), 1)
            self.assertEqual(observed[0]["schema"], auto_integrator.LOCK_SCHEMA)
            self.assertEqual(observed[0]["state"], "held")
            self.assertEqual(observed[0]["pid"], os.getpid())

    def test_separate_process_cannot_share_merge_owner_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            lock_path = Path(tmp_dir) / "auto-integrator.lock"
            script = (
                "import sys; from pathlib import Path; "
                "from scripts.git.auto_integrator import lock_file; "
                f"p=Path({str(lock_path)!r}); "
                "ctx=lock_file(p); ctx.__enter__(); print('ready', flush=True); "
                "sys.stdin.readline(); ctx.__exit__(None,None,None)"
            )
            child = subprocess.Popen(
                [sys.executable, "-c", script],
                cwd=REPO_ROOT,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                self.assertEqual(child.stdout.readline().strip(), "ready")
                with self.assertRaises(auto_integrator.IntegrationLockHeld):
                    with auto_integrator.lock_file(lock_path):
                        self.fail("separate process shared merge authority")
            finally:
                child.communicate("release\n", timeout=5)
            self.assertEqual(child.returncode, 0)

    def test_main_reports_active_lock_as_machine_readable_skip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            lock_path = root / "auto-integrator.lock"
            status_file = root / "ai-status.json"
            config_file = root / "config.json"
            status_file.write_text('{"tasks": []}\n', encoding="utf-8")
            config_file.write_text("{}\n", encoding="utf-8")

            output = io.StringIO()
            with auto_integrator.lock_file(lock_path):
                with mock.patch.object(
                    auto_integrator,
                    "load_settings",
                    return_value=auto_integrator.Settings(lock_path=lock_path),
                ):
                    with mock.patch("sys.stdout", output):
                        returncode = auto_integrator.main(
                            [
                                "--status-file",
                                str(status_file),
                                "--config-file",
                                str(config_file),
                                "--json",
                            ]
                        )
                    plain_output = io.StringIO()
                    plain_error = io.StringIO()
                    with mock.patch("sys.stdout", plain_output), mock.patch(
                        "sys.stderr", plain_error
                    ):
                        plain_returncode = auto_integrator.main(
                            [
                                "--status-file",
                                str(status_file),
                                "--config-file",
                                str(config_file),
                            ]
                        )

            payload = json.loads(output.getvalue())
            self.assertEqual(returncode, 0)
            self.assertTrue(payload["skipped"])
            self.assertEqual(payload["reason"], "integration_lock_held")
            self.assertEqual(payload["candidate_count"], 0)
            self.assertEqual(payload["results"], [])
            self.assertEqual(plain_returncode, 0)
            self.assertIn("skipped reason=integration_lock_held", plain_output.getvalue())
            self.assertEqual(plain_error.getvalue(), "")

    def test_main_reports_corrupt_lock_as_machine_readable_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            lock_path = root / "auto-integrator.lock"
            status_file = root / "ai-status.json"
            config_file = root / "config.json"
            lock_path.write_text("not-json\n", encoding="utf-8")
            status_file.write_text('{"tasks": []}\n', encoding="utf-8")
            config_file.write_text("{}\n", encoding="utf-8")

            output = io.StringIO()
            with mock.patch.object(
                auto_integrator,
                "load_settings",
                return_value=auto_integrator.Settings(lock_path=lock_path),
            ), mock.patch("sys.stdout", output):
                returncode = auto_integrator.main(
                    [
                        "--status-file",
                        str(status_file),
                        "--config-file",
                        str(config_file),
                        "--json",
                    ]
                )

            payload = json.loads(output.getvalue())
            self.assertEqual(returncode, 2)
            self.assertFalse(payload["skipped"])
            self.assertEqual(payload["reason"], "integration_lock_error")
            self.assertIn("metadata is corrupt", payload["detail"])

    def test_active_kernel_lock_is_not_stolen_and_owner_is_visible(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            lock_path = Path(tmp_dir) / "auto-integrator.lock"
            with auto_integrator.lock_file(lock_path):
                held = json.loads(lock_path.read_text(encoding="utf-8"))
                self.assertEqual(held["schema"], auto_integrator.LOCK_SCHEMA)
                self.assertEqual(held["state"], "held")
                self.assertEqual(held["owner"], "supervisor_integration_runner")
                self.assertTrue(held["owner_id"])
                self.assertEqual(held["pid"], os.getpid())
                with self.assertRaisesRegex(
                    auto_integrator.IntegrationLockHeld, "lock is already held"
                ):
                    with auto_integrator.lock_file(lock_path):
                        self.fail("active lock was stolen")

            released = json.loads(lock_path.read_text(encoding="utf-8"))
            self.assertEqual(released["state"], "released")
            self.assertIn("released_at", released)

    def test_dead_legacy_owner_is_recovered(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            lock_path = Path(tmp_dir) / "auto-integrator.lock"
            lock_path.write_text(
                json.dumps({"pid": 2_147_483_647, "created_at": 1}) + "\n",
                encoding="utf-8",
            )

            with auto_integrator.lock_file(lock_path):
                held = json.loads(lock_path.read_text(encoding="utf-8"))
                self.assertEqual(held["state"], "held")
                self.assertEqual(held["recovered_from"]["pid"], 2_147_483_647)

            self.assertEqual(
                json.loads(lock_path.read_text(encoding="utf-8"))["state"],
                "released",
            )

    def test_legacy_unlink_recreate_race_retries_on_the_path_inode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            lock_path = Path(tmp_dir) / "auto-integrator.lock"
            lock_path.write_text(
                json.dumps(
                    {
                        "schema": auto_integrator.LOCK_SCHEMA,
                        "state": "released",
                        "pid": 2_147_483_647,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            real_read = auto_integrator._read_lock_metadata
            reads = 0
            first_inode = 0

            def unlink_during_first_metadata_read(handle: Any) -> dict[str, Any]:
                nonlocal reads, first_inode
                reads += 1
                if reads == 1:
                    first_inode = os.fstat(handle.fileno()).st_ino
                    lock_path.unlink()
                    lock_path.write_text(
                        json.dumps(
                            {
                                "schema": auto_integrator.LOCK_SCHEMA,
                                "state": "released",
                                "pid": 2_147_483_647,
                            }
                        )
                        + "\n",
                        encoding="utf-8",
                    )
                    return {
                        "schema": auto_integrator.LOCK_SCHEMA,
                        "state": "released",
                        "pid": 2_147_483_647,
                    }
                return real_read(handle)

            with mock.patch.object(
                auto_integrator,
                "_read_lock_metadata",
                side_effect=unlink_during_first_metadata_read,
            ):
                with auto_integrator.lock_file(lock_path):
                    held = json.loads(lock_path.read_text(encoding="utf-8"))
                    self.assertEqual(held["state"], "held")
                    self.assertNotEqual(lock_path.stat().st_ino, first_inode)

            self.assertEqual(reads, 2)
            self.assertEqual(
                json.loads(lock_path.read_text(encoding="utf-8"))["state"],
                "released",
            )

    def test_live_legacy_owner_is_not_stolen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            lock_path = Path(tmp_dir) / "auto-integrator.lock"
            lock_path.write_text(
                json.dumps(
                    {"pid": os.getpid(), "created_at": int(auto_integrator.time.time())}
                )
                + "\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(
                auto_integrator.IntegrationLockHeld, "legacy lock has a live owner"
            ):
                with auto_integrator.lock_file(lock_path):
                    self.fail("live legacy owner was stolen")

    def test_unwritable_lock_parent_fails_before_execution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            lock_path = Path(tmp_dir) / "auto-integrator.lock"
            with mock.patch.object(
                auto_integrator, "_directory_is_writable", return_value=False
            ):
                with self.assertRaisesRegex(
                    auto_integrator.IntegrationLockError, "lock parent is not writable"
                ):
                    with auto_integrator.lock_file(lock_path):
                        self.fail("unwritable lock parent was accepted")


class IntegrationReceiptWiringTests(unittest.TestCase):
    """DTG-INT-01: the auto-integrator's own call sites into
    ``rewrite.integration_receipt``. Schema/authority/mutation correctness is
    covered exhaustively in ``.orchestrator/rewrite/test_integration_receipt.py``;
    these tests only prove the wiring -- when the write is attempted, with
    what identity, and that it never turns a real merge/reconciliation
    outcome into a failure.
    """

    VALID_FALSE_REVIEW_POLICY = {
        "review_gate": {"github_review_bridge_required": False},
        "branch_workflow": {
            "task_pr": {
                "required_status_checks": [
                    "Commit trailers",
                    "Runtime mirror guard",
                    "Smoke acceptance",
                ]
            }
        },
    }
    REQUIRED_TRUE_REVIEW_POLICY = {
        "review_gate": {"github_review_bridge_required": True},
        "branch_workflow": {
            "task_pr": {
                "required_status_checks": [
                    "Commit trailers",
                    "Runtime mirror guard",
                    "Smoke acceptance",
                    "Pantheon canonical review gate",
                ]
            }
        },
    }

    def _receipted_task(self, **overrides) -> dict[str, Any]:
        task = {
            "id": "ABC-001",
            "status": "review_approved",
            "generation": 1,
            "owner": "Codex",
            "reviewer": "Claude",
            "review_binding": {
                "pr": 44,
                "head_sha": APPROVED_HEAD,
                "head_branch": "task/ABC-001",
                "base": "dev",
            },
        }
        task.update(overrides)
        return task

    def test_candidates_skip_a_row_with_a_matching_integration_receipt(self) -> None:
        receipt = {
            "version": 1,
            "result": "landed",
            "observation": "performed_merge",
            "task_generation": 1,
            "repository": "ajoe734/pantheon",
            "target_branch": "dev",
            "pr": 44,
            "head_sha": APPROVED_HEAD,
            "merge_commit_sha": "b" * 40,
            "observed_at": "2026-06-12T01:01:07Z",
            "source": "canonical_auto_integrator",
        }
        state = {"tasks": [self._receipted_task(integration_receipt=receipt)]}
        candidates = auto_integrator.integration_candidates(state)
        self.assertEqual(candidates, [])

    def test_candidates_still_include_a_row_whose_receipt_is_stale(self) -> None:
        stale_receipt = {
            "version": 1,
            "result": "landed",
            "observation": "performed_merge",
            "task_generation": 1,
            "repository": "ajoe734/pantheon",
            "target_branch": "dev",
            "pr": 44,
            "head_sha": "c" * 40,  # a different, no-longer-current approved head
            "merge_commit_sha": "b" * 40,
            "observed_at": "2026-06-12T01:01:07Z",
            "source": "canonical_auto_integrator",
        }
        state = {"tasks": [self._receipted_task(integration_receipt=stale_receipt)]}
        candidates = auto_integrator.integration_candidates(state)
        self.assertEqual([c.task_id for c in candidates], ["ABC-001"])

    def test_candidates_skip_execute_plans_row_with_matching_receipt(self) -> None:
        receipt = {
            "version": 1,
            "result": "landed",
            "observation": "reconciled_existing_merge",
            "task_generation": 1,
            "repository": "ajoe734/execute-plans",
            "target_branch": "dev",
            "pr": 747,
            "head_sha": APPROVED_HEAD,
            "merge_commit_sha": "f" * 40,
            "observed_at": "2026-09-08T04:45:00Z",
            "source": "canonical_auto_integrator",
        }
        task = self._receipted_task(
            id="OPS-FE-REVIEW-PROOF-001",
            target_repo="execute-plans",
            review_binding={
                "pr": 747,
                "head_sha": APPROVED_HEAD,
                "head_branch": "task/OPS-FE-REVIEW-PROOF-001",
                "base": "dev",
            },
            integration_receipt=receipt,
        )
        state = {"tasks": [task]}
        candidates = auto_integrator.integration_candidates(state)
        self.assertEqual(candidates, [])

    def test_candidates_still_include_execute_plans_row_whose_receipt_is_stale(self) -> None:
        stale_receipt = {
            "version": 1,
            "result": "landed",
            "observation": "reconciled_existing_merge",
            "task_generation": 1,
            "repository": "ajoe734/execute-plans",
            "target_branch": "dev",
            "pr": 747,
            "head_sha": "c" * 40,  # different head
            "merge_commit_sha": "f" * 40,
            "observed_at": "2026-09-08T04:45:00Z",
            "source": "canonical_auto_integrator",
        }
        task = self._receipted_task(
            id="OPS-FE-REVIEW-PROOF-001",
            target_repo="execute-plans",
            review_binding={
                "pr": 747,
                "head_sha": APPROVED_HEAD,
                "head_branch": "task/OPS-FE-REVIEW-PROOF-001",
                "base": "dev",
            },
            integration_receipt=stale_receipt,
        )
        state = {"tasks": [task]}
        candidates = auto_integrator.integration_candidates(state)
        self.assertEqual([c.task_id for c in candidates], ["OPS-FE-REVIEW-PROOF-001"])

    def test_event_path_resolves_from_config_when_env_unset(self) -> None:
        """Regression test for a live-canary finding (2026-08-30): the
        cron-launched auto-integrator does not inherit
        PANTHEON_TASK_STATE_STORE_MODE/PANTHEON_TASK_STATE_EVENT_LOG the way a
        supervisor-spawned worker does. Without a config fallback, every
        receipt landed only in the flat ai-status.json projection; the very
        next governed ai_status.py command (which reads from the V2 journal)
        silently reverted it within seconds. The live config's own
        task_state_store block must be consulted directly."""

        config = {
            "task_state_store": {
                "mode": "authoritative",
                "event_log": "/home/lupin/pantheon-ci-deploy/runtime/task-state-events-v2.jsonl",
            }
        }
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PANTHEON_TASK_STATE_STORE_MODE", None)
            os.environ.pop("PANTHEON_TASK_STATE_EVENT_LOG", None)
            result = auto_integrator._canonical_task_state_event_path(config)
        self.assertEqual(
            result, Path("/home/lupin/pantheon-ci-deploy/runtime/task-state-events-v2.jsonl")
        )

    def test_event_path_env_var_still_wins_over_config(self) -> None:
        config = {
            "task_state_store": {
                "mode": "authoritative",
                "event_log": "/from-config.jsonl",
            }
        }
        with mock.patch.dict(
            os.environ,
            {
                "PANTHEON_TASK_STATE_STORE_MODE": "authoritative",
                "PANTHEON_TASK_STATE_EVENT_LOG": "/from-env.jsonl",
            },
        ):
            result = auto_integrator._canonical_task_state_event_path(config)
        self.assertEqual(result, Path("/from-env.jsonl"))

    def test_event_path_none_without_config_or_env(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PANTHEON_TASK_STATE_STORE_MODE", None)
            os.environ.pop("PANTHEON_TASK_STATE_EVENT_LOG", None)
            self.assertIsNone(auto_integrator._canonical_task_state_event_path(None))
            self.assertIsNone(auto_integrator._canonical_task_state_event_path({}))

    def test_event_path_none_when_config_mode_not_authoritative(self) -> None:
        config = {"task_state_store": {"mode": "legacy", "event_log": "/x.jsonl"}}
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PANTHEON_TASK_STATE_STORE_MODE", None)
            os.environ.pop("PANTHEON_TASK_STATE_EVENT_LOG", None)
            self.assertIsNone(auto_integrator._canonical_task_state_event_path(config))

    def test_execute_merge_persists_receipt_through_config_resolved_v2_journal(self) -> None:
        """End-to-end: with only the config (no env vars) carrying V2 store
        identity, a real merge's receipt must reach the V2 journal, not just
        the flat projection -- otherwise the very next governed command
        reverts it (the exact live bug this regression test targets)."""

        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        runner = FakeRunner(pr=green_pr(number=44), merge_sha="e" * 40)

        with tempfile.TemporaryDirectory() as tmp_dir:
            status_file = self._fresh_state_file(tmp_dir)
            event_path = Path(tmp_dir) / "task-state-events-v2.jsonl"
            # Seed the V2 journal with the same initial state the flat status
            # file carries, as production keeps both in sync before any
            # receipt write is attempted.
            task_state_store.append_state_commit(
                event_path,
                json.loads(status_file.read_text(encoding="utf-8")),
                source="test-seed",
            )
            lock_path = Path(tmp_dir) / "auto-integrator.lock"
            config = {
                "paths": {"status_file": str(status_file)},
                "task_state_store": {"mode": "authoritative", "event_log": str(event_path)},
                **self.VALID_FALSE_REVIEW_POLICY,
            }
            with mock.patch.dict(os.environ, {}, clear=False), mock.patch.object(
                auto_integrator.integration_receipt,
                "validate_status_command_runtime",
                return_value={},
            ), auto_integrator.lock_file(lock_path):
                # This test's own worktree is not named after its HEAD sha (unlike a
                # promoted command-runtimes/<sha> checkout), so the promoted-runtime
                # identity check -- already exhaustively covered in
                # test_integration_receipt.py -- is bypassed here; this test's own
                # focus is V2 persistence, not that plumbing.
                os.environ.pop("PANTHEON_TASK_STATE_STORE_MODE", None)
                os.environ.pop("PANTHEON_TASK_STATE_EVENT_LOG", None)
                result = auto_integrator.integrate_candidate(
                    candidate,
                    auto_integrator.Settings(smoke_commands=("true",), lock_path=lock_path),
                    runner,
                    execute=True,
                    gate=approved_gate(),
                    config=config,
                    canonical_state_file=status_file,
                    status_root=status_file.parent,
                )

            self.assertEqual(result.action, "merged")
            self.assertTrue(event_path.exists())
            events = [
                json.loads(line) for line in event_path.read_text().splitlines() if line.strip()
            ]
            self.assertEqual(len(events), 2)  # the seed commit, then the receipt commit
            self.assertEqual(events[-1]["source"], "canonical_auto_integrator")
            snapshot = task_state_store.load_snapshot(event_path)
            committed_task = next(
                t for t in snapshot["state"]["tasks"] if t["id"] == "ABC-001"
            )
            self.assertIn("integration_receipt", committed_task)

    @staticmethod
    def _fresh_state_file(
        tmp_dir: str,
        task_id: str = "ABC-001",
        target_repo: str | None = None,
        pr: int = 44,
        *,
        owner: str = "Codex",
        reviewer: str = "Claude",
    ) -> Path:
        """A real status file matching ``approved_gate``'s fixture state, so
        the final pre-merge revalidation (which re-reads this file from disk)
        finds the same approved row the dry-run planning stage saw."""

        path = Path(tmp_dir) / "ai-status.json"
        task = {
            "id": task_id,
            "title": "Ready",
            "status": "review_approved",
            "owner": owner,
            "reviewer": reviewer,
            "generation": 1,
            "review_binding": {
                "pr": pr,
                "head_sha": APPROVED_HEAD,
                "head_branch": f"task/{task_id}",
                "base": "dev",
            },
        }
        if target_repo is not None:
            task["target_repo"] = target_repo
        path.write_text(
            json.dumps({"tasks": [task]}),
            encoding="utf-8",
        )
        return path

    def test_execute_plans_already_merged_writes_reconciled_receipt_and_consumes_candidate(
        self,
    ) -> None:
        """DTG-INT-01: regression test reproducing the execute-plans #747 defect.
        The sole auto-integrator reconciling an already-merged execute-plans PR
        must successfully write an integration_receipt with its repository slug,
        and subsequent ticks must skip candidate re-evaluation."""
        task_id = "OPS-FE-REVIEW-PROOF-001"
        pr_number = 747
        merge_commit = "fda58bb05052c90e0e18310666ad174b5ab3ff51"
        ep_root = Path("/fake/execute-plans")
        candidate = auto_integrator.TaskCandidate(
            task_id=task_id,
            title="Frontend Review Proof",
            owner="Antigravity",
            reviewer="Codex",
            branch=f"task/{task_id}",
            repository_id="execute_plans",
            repository_slug="ajoe734/execute-plans",
            repository_root=ep_root,
            target_branch="dev",
            raw_task={
                "id": task_id,
                "target_repo": "execute-plans",
                "status": "review_approved",
                "generation": 1,
                "owner": "Antigravity",
                "reviewer": "Codex",
                "review_binding": {
                    "pr": pr_number,
                    "head_sha": APPROVED_HEAD,
                    "head_branch": f"task/{task_id}",
                    "base": "dev",
                },
            },
        )
        reconciled_pr = green_ep_pr(number=pr_number, task_id=task_id)
        reconciled_pr["state"] = "MERGED"
        reconciled_pr["mergeCommit"] = {"oid": merge_commit}
        reconciled_pr["mergedAt"] = "2026-06-12T01:01:07Z"
        runner = FakeRunner(pr=None, merged_pr=reconciled_pr)

        with tempfile.TemporaryDirectory() as tmp_dir:
            status_file = self._fresh_state_file(
                tmp_dir,
                task_id=task_id,
                target_repo="execute-plans",
                pr=pr_number,
                owner="Antigravity",
                reviewer="Codex",
            )
            lock_path = Path(tmp_dir) / "auto-integrator.lock"
            config = {
                "paths": {"status_file": str(status_file)},
                **self.VALID_FALSE_REVIEW_POLICY,
            }
            with mock.patch.dict(os.environ, {}, clear=False), mock.patch.object(
                auto_integrator.integration_receipt,
                "validate_status_command_runtime",
                return_value={},
            ), auto_integrator.lock_file(lock_path):
                os.environ.pop("PANTHEON_TASK_STATE_STORE_MODE", None)
                os.environ.pop("PANTHEON_TASK_STATE_EVENT_LOG", None)
                result = auto_integrator.integrate_candidate(
                    candidate,
                    auto_integrator.Settings(lock_path=lock_path),
                    runner,
                    execute=True,
                    gate=approved_gate(
                        task_id=task_id,
                        pr_number=pr_number,
                        owner="Antigravity",
                        reviewer="Codex",
                    ),
                    config=config,
                    canonical_state_file=status_file,
                    status_root=status_file.parent,
                )

            self.assertEqual(result.action, "already_merged")
            on_disk = json.loads(status_file.read_text())
            receipt = on_disk["tasks"][0].get("integration_receipt")
            self.assertIsNotNone(receipt)
            self.assertEqual(receipt["repository"], "ajoe734/execute-plans")
            self.assertEqual(receipt["target_branch"], "dev")
            self.assertEqual(receipt["pr"], pr_number)
            self.assertEqual(receipt["head_sha"], APPROVED_HEAD)
            self.assertEqual(receipt["merge_commit_sha"], merge_commit)
            self.assertEqual(
                receipt["observation"],
                auto_integrator.integration_receipt.RECEIPT_OBSERVATION_RECONCILED,
            )

            # Subsequent tick skips candidate without any action
            candidates = auto_integrator.integration_candidates(on_disk, config=config)
            self.assertEqual(candidates, [])

    def test_execute_plans_performed_merge_writes_receipt_and_consumes_candidate(
        self,
    ) -> None:
        """Performed merge for execute-plans records a performed_merge receipt."""
        task_id = "OPS-FE-REVIEW-PROOF-001"
        pr_number = 747
        merge_commit = "fda58bb05052c90e0e18310666ad174b5ab3ff51"
        ep_root = Path("/fake/execute-plans")
        candidate = auto_integrator.TaskCandidate(
            task_id=task_id,
            title="Frontend Review Proof",
            owner="Antigravity",
            reviewer="Codex",
            branch=f"task/{task_id}",
            repository_id="execute_plans",
            repository_slug="ajoe734/execute-plans",
            repository_root=ep_root,
            target_branch="dev",
            raw_task={
                "id": task_id,
                "target_repo": "execute-plans",
                "status": "review_approved",
                "generation": 1,
                "owner": "Antigravity",
                "reviewer": "Codex",
                "review_binding": {
                    "pr": pr_number,
                    "head_sha": APPROVED_HEAD,
                    "head_branch": f"task/{task_id}",
                    "base": "dev",
                },
            },
        )
        runner = FakeRunner(
            pr=green_ep_pr(number=pr_number, task_id=task_id), merge_sha=merge_commit
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            status_file = self._fresh_state_file(
                tmp_dir,
                task_id=task_id,
                target_repo="execute-plans",
                pr=pr_number,
                owner="Antigravity",
                reviewer="Codex",
            )
            lock_path = Path(tmp_dir) / "auto-integrator.lock"
            config = {
                "paths": {"status_file": str(status_file)},
                **self.VALID_FALSE_REVIEW_POLICY,
            }
            with mock.patch.dict(os.environ, {}, clear=False), mock.patch.object(
                auto_integrator.integration_receipt,
                "validate_status_command_runtime",
                return_value={},
            ), auto_integrator.lock_file(lock_path):
                os.environ.pop("PANTHEON_TASK_STATE_STORE_MODE", None)
                os.environ.pop("PANTHEON_TASK_STATE_EVENT_LOG", None)
                result = auto_integrator.integrate_candidate(
                    candidate,
                    auto_integrator.Settings(smoke_commands=("true",), lock_path=lock_path),
                    runner,
                    execute=True,
                    gate=approved_gate(
                        task_id=task_id,
                        pr_number=pr_number,
                        owner="Antigravity",
                        reviewer="Codex",
                    ),
                    config=config,
                    canonical_state_file=status_file,
                    status_root=status_file.parent,
                )

            self.assertEqual(result.action, "merged")
            on_disk = json.loads(status_file.read_text())
            receipt = on_disk["tasks"][0].get("integration_receipt")
            self.assertIsNotNone(receipt)
            self.assertEqual(receipt["repository"], "ajoe734/execute-plans")
            self.assertEqual(receipt["target_branch"], "dev")
            self.assertEqual(receipt["pr"], pr_number)
            self.assertEqual(receipt["head_sha"], APPROVED_HEAD)
            self.assertEqual(receipt["merge_commit_sha"], merge_commit)
            self.assertEqual(
                receipt["observation"],
                auto_integrator.integration_receipt.RECEIPT_OBSERVATION_PERFORMED_MERGE,
            )

            # Subsequent tick skips candidate
            candidates = auto_integrator.integration_candidates(on_disk, config=config)
            self.assertEqual(candidates, [])

    def test_execute_merge_writes_a_performed_merge_receipt(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        runner = FakeRunner(pr=green_pr(number=44), merge_sha="e" * 40)

        with tempfile.TemporaryDirectory() as tmp_dir:
            status_file = self._fresh_state_file(tmp_dir)
            config = {
                "paths": {"status_file": str(status_file)},
                **self.VALID_FALSE_REVIEW_POLICY,
            }
            with mock.patch.object(
                auto_integrator.integration_receipt, "record_integration_receipt"
            ) as stub:
                result = auto_integrator.integrate_candidate(
                    candidate,
                    auto_integrator.Settings(smoke_commands=("true",)),
                    runner,
                    execute=True,
                    gate=approved_gate(),
                    config=config,
                    canonical_state_file=status_file,
                )

        self.assertEqual(result.action, "merged")
        stub.assert_called_once()
        kwargs = stub.call_args.kwargs
        self.assertEqual(kwargs["task_id"], "ABC-001")
        self.assertEqual(kwargs["merge_commit_sha"], "e" * 40)
        self.assertEqual(
            kwargs["observation"], auto_integrator.integration_receipt.RECEIPT_OBSERVATION_PERFORMED_MERGE
        )
        self.assertEqual(kwargs["expected_delivery_binding"].pr, 44)
        self.assertEqual(kwargs["expected_delivery_binding"].head_sha, APPROVED_HEAD)
        self.assertEqual(kwargs["config"], config)

    def test_execute_already_merged_writes_a_reconciled_receipt(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        reconciled_pr = merged_pr(number=55)
        reconciled_pr["mergeCommit"] = {"oid": "d" * 40}
        runner = FakeRunner(pr=None, merged_pr=reconciled_pr)
        config = {
            "paths": {"status_file": "/tmp/does-not-matter/ai-status.json"},
            **self.VALID_FALSE_REVIEW_POLICY,
        }

        with mock.patch.object(
            auto_integrator.integration_receipt, "record_integration_receipt"
        ) as stub:
            result = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(),
                runner,
                execute=True,
                gate=approved_gate(pr_number=55),
                config=config,
                canonical_state_file=Path("/tmp/does-not-matter/ai-status.json"),
            )

        self.assertEqual(result.action, "already_merged")
        stub.assert_called_once()
        kwargs = stub.call_args.kwargs
        self.assertEqual(
            kwargs["observation"], auto_integrator.integration_receipt.RECEIPT_OBSERVATION_RECONCILED
        )
        self.assertEqual(kwargs["merge_commit_sha"], "d" * 40)

    def test_dry_run_never_writes_a_receipt(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        runner = FakeRunner(pr=green_pr(number=44))
        config = {
            "paths": {"status_file": "/tmp/does-not-matter/ai-status.json"},
            **self.VALID_FALSE_REVIEW_POLICY,
        }

        with mock.patch.object(
            auto_integrator.integration_receipt, "record_integration_receipt"
        ) as stub:
            result = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(smoke_commands=("true",)),
                runner,
                execute=False,
                gate=approved_gate(),
                config=config,
            )

        self.assertIn(result.action, {"would_merge", "merged"})
        stub.assert_not_called()

    def test_execute_without_config_never_writes_a_receipt(self) -> None:
        """Every pre-existing caller in this file omits ``config`` -- that
        must keep behaving exactly as before this feature existed."""

        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        runner = FakeRunner(pr=green_pr(number=44))

        with mock.patch.object(
            auto_integrator.integration_receipt, "record_integration_receipt"
        ) as stub:
            result = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(smoke_commands=("true",)),
                runner,
                execute=True,
                gate=approved_gate(),
            )

        self.assertEqual(result.action, "merged")
        stub.assert_not_called()

    def test_receipt_write_failure_does_not_fail_a_real_merge_result(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        runner = FakeRunner(pr=green_pr(number=44), merge_sha="e" * 40)

        with tempfile.TemporaryDirectory() as tmp_dir:
            status_file = self._fresh_state_file(tmp_dir)
            config = {
                "paths": {"status_file": str(status_file)},
                **self.VALID_FALSE_REVIEW_POLICY,
            }
            with mock.patch.object(
                auto_integrator.integration_receipt,
                "record_integration_receipt",
                side_effect=auto_integrator.integration_receipt.IntegrationReceiptAuthorityError("boom"),
            ):
                result = auto_integrator.integrate_candidate(
                    candidate,
                    auto_integrator.Settings(smoke_commands=("true",)),
                    runner,
                    execute=True,
                    gate=approved_gate(),
                    config=config,
                    canonical_state_file=status_file,
                )

        self.assertEqual(result.action, "merged")
        self.assertIn("left ABC-001 in review_approved for owner finalization", result.detail)

    def test_record_merge_integration_receipt_binds_held_descriptor_device_and_inode(
        self,
    ) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
            raw_task={"generation": 1},
        )
        with tempfile.TemporaryDirectory() as tmp_dir:
            lock_path = Path(tmp_dir) / "lock.json"
            status_file = self._fresh_state_file(tmp_dir)
            with auto_integrator.lock_file(lock_path):
                held_stat = os.stat(lock_path)
                with mock.patch.object(
                    auto_integrator.integration_receipt, "record_integration_receipt"
                ) as record:
                    auto_integrator._record_merge_integration_receipt(
                        candidate,
                        observation="reconciled_already_merged",
                        pr=44,
                        head_sha=APPROVED_HEAD,
                        merge_commit_sha="e" * 40,
                        status_root=Path(tmp_dir),
                        status_file=status_file,
                        config={"paths": {"status_file": str(status_file)}},
                        lock_path=lock_path,
                    )
                authority = record.call_args.kwargs["authority"]
                self.assertEqual(authority.lock_inode, held_stat.st_ino)
                self.assertEqual(authority.lock_device, held_stat.st_dev)
                self.assertEqual(authority.lock_pid, os.getpid())

    def test_replaced_lock_inode_fails_authority_and_leaves_flat_state_and_v2_journal_unchanged(
        self,
    ) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
            raw_task={
                "id": "ABC-001",
                "status": "review_approved",
                "generation": 1,
                "owner": "Codex",
                "reviewer": "Claude",
                "review_binding": {
                    "pr": 44,
                    "head_sha": APPROVED_HEAD,
                    "head_branch": "task/ABC-001",
                    "base": "dev",
                },
            },
        )
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            status_file = self._fresh_state_file(tmp_dir)
            event_path = tmp_path / "task-state-events-v2.jsonl"
            task_state_store.append_state_commit(
                event_path,
                json.loads(status_file.read_text(encoding="utf-8")),
                source="test-seed",
            )
            state_before = status_file.read_bytes()
            events_before = event_path.read_bytes()

            lock_path = tmp_path / "auto-integrator.lock"
            with auto_integrator.lock_file(lock_path):
                original_inode = lock_path.stat().st_ino
                replacement = tmp_path / "replacement.lock"
                replacement.write_bytes(lock_path.read_bytes())
                with replacement.open("r+") as second:
                    fcntl.flock(second, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    os.replace(replacement, lock_path)
                    self.assertNotEqual(lock_path.stat().st_ino, original_inode)
                    config = {
                        "paths": {"status_file": str(status_file)},
                        "task_state_store": {
                            "mode": "authoritative",
                            "event_log": str(event_path),
                        },
                    }
                    with mock.patch.object(
                        auto_integrator.integration_receipt,
                        "validate_status_command_runtime",
                        return_value={},
                    ):
                        auto_integrator._record_merge_integration_receipt(
                            candidate,
                            observation=auto_integrator.integration_receipt.RECEIPT_OBSERVATION_RECONCILED,
                            pr=44,
                            head_sha=APPROVED_HEAD,
                            merge_commit_sha="e" * 40,
                            status_root=tmp_path,
                            status_file=status_file,
                            config=config,
                            lock_path=lock_path,
                        )

            # Flat state and V2 journal remain unchanged
            self.assertEqual(status_file.read_bytes(), state_before)
            self.assertEqual(event_path.read_bytes(), events_before)

    def test_canonical_review_gate_red_with_proof_tag_re_dispatches_and_waits(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        pr = green_pr(number=44)
        pr["statusCheckRollup"].append(
            {"name": auto_integrator.github_review_bridge.CANONICAL_REVIEW_CONTEXT, "conclusion": "FAILURE"}
        )
        runner = FakeRunner(pr=pr)
        tag_ref = f"refs/tags/{auto_integrator.github_review_bridge.review_proof_tag_name(decision='approve', head_sha=APPROVED_HEAD)}"
        runner.tag_payloads[tag_ref] = {"ref": tag_ref, "object": {"sha": APPROVED_HEAD, "type": "commit"}}

        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=True,
            gate=approved_gate(),
            config=self.REQUIRED_TRUE_REVIEW_POLICY,
        )

        self.assertEqual(result.action, "waiting")
        self.assertIn("re-dispatched workflow for verified proof tag", result.detail)
        self.assertIsNone(result.unblock_task_id)
        self.assertEqual(len(runner.dispatches), 1)
        self.assertEqual(runner.dispatches[0]["inputs"]["head_sha"], APPROVED_HEAD)
        self.assertFalse(any(command[:3] == ["gh", "pr", "merge"] for command in runner.commands))

    def test_queued_dispatched_gate_run_is_not_redispatched_every_tick(self) -> None:
        """Livelock: a runner queue longer than a tick must not re-dispatch."""
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001", title="Ready", owner="Codex", reviewer="Claude",
            branch="task/ABC-001",
        )
        pr = green_pr(number=44)
        pr["statusCheckRollup"].append(
            {"name": auto_integrator.github_review_bridge.CANONICAL_REVIEW_CONTEXT, "conclusion": "FAILURE"}
        )
        runner = FakeRunner(pr=pr)
        tag_ref = f"refs/tags/{auto_integrator.github_review_bridge.review_proof_tag_name(decision='approve', head_sha=APPROVED_HEAD)}"
        runner.tag_payloads[tag_ref] = {"ref": tag_ref, "object": {"sha": APPROVED_HEAD, "type": "commit"}}
        details = []
        for _tick in range(5):
            result = auto_integrator.integrate_candidate(
                candidate, auto_integrator.Settings(), runner, execute=True,
                gate=approved_gate(), config=self.REQUIRED_TRUE_REVIEW_POLICY,
            )
            self.assertEqual(result.action, "waiting")
            details.append(result.detail)
        self.assertEqual(len(runner.dispatches), 1)
        self.assertIn("re-dispatched workflow", details[0])
        for detail in details[1:]:
            self.assertIn("not re-dispatching", detail)
            self.assertIn("queued", detail)

    def test_stale_gate_run_allows_one_more_dispatch(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001", title="Ready", owner="Codex", reviewer="Claude",
            branch="task/ABC-001",
        )
        pr = green_pr(number=44)
        pr["statusCheckRollup"].append(
            {"name": auto_integrator.github_review_bridge.CANONICAL_REVIEW_CONTEXT, "conclusion": "FAILURE"}
        )
        runner = FakeRunner(pr=pr)
        tag_ref = f"refs/tags/{auto_integrator.github_review_bridge.review_proof_tag_name(decision='approve', head_sha=APPROVED_HEAD)}"
        runner.tag_payloads[tag_ref] = {"ref": tag_ref, "object": {"sha": APPROVED_HEAD, "type": "commit"}}
        runner.workflow_runs.append(
            {
                "id": 1, "status": "completed",
                "display_title": f"Canonical Review Gate {APPROVED_HEAD}",
                "created_at": "2020-01-01T00:00:00Z",
            }
        )
        result = auto_integrator.integrate_candidate(
            candidate, auto_integrator.Settings(), runner, execute=True,
            gate=approved_gate(), config=self.REQUIRED_TRUE_REVIEW_POLICY,
        )
        self.assertIn("re-dispatched workflow", result.detail)
        self.assertEqual(len(runner.dispatches), 1)

    def test_canonical_review_gate_absent_with_proof_tag_re_dispatches_and_waits(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        pr = green_pr(number=44)
        pr["statusCheckRollup"] = [
            item
            for item in pr["statusCheckRollup"]
            if item.get("name") != auto_integrator.github_review_bridge.CANONICAL_REVIEW_CONTEXT
        ]
        runner = FakeRunner(pr=pr)
        tag_ref = f"refs/tags/{auto_integrator.github_review_bridge.review_proof_tag_name(decision='approve', head_sha=APPROVED_HEAD)}"
        runner.tag_payloads[tag_ref] = {"ref": tag_ref, "object": {"sha": APPROVED_HEAD, "type": "commit"}}

        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=True,
            gate=approved_gate(),
            config=self.REQUIRED_TRUE_REVIEW_POLICY,
        )

        self.assertEqual(result.action, "waiting")
        self.assertIn("re-dispatched workflow for verified proof tag", result.detail)
        self.assertEqual(len(runner.dispatches), 1)
        self.assertIsNone(result.unblock_task_id)

    def test_substantive_check_failure_opens_ci_red_without_redispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            status_root = Path(tmp_dir)
            candidate = auto_integrator.TaskCandidate(
                task_id="ABC-001",
                title="Ready",
                owner="Codex",
                reviewer="Claude",
                branch="task/ABC-001",
                raw_task={"generation": 7, "delivery_binding": {"pr": 44, "head_sha": APPROVED_HEAD}},
            )
            pr = green_pr(number=44)
            pr["statusCheckRollup"].extend([
                {"name": auto_integrator.github_review_bridge.CANONICAL_REVIEW_CONTEXT, "conclusion": "FAILURE"},
                {"name": "test-suite", "conclusion": "FAILURE"},
            ])
            runner = FakeRunner(pr=pr)
            tag_ref = f"refs/tags/{auto_integrator.github_review_bridge.review_proof_tag_name(decision='approve', head_sha=APPROVED_HEAD)}"
            runner.tag_payloads[tag_ref] = {"ref": tag_ref, "object": {"sha": APPROVED_HEAD, "type": "commit"}}

            result = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(
                    status_identity_sha256="d" * 64,
                    command_runtime_sha="b" * 40,
                ),
                runner,
                status_root=status_root,
                execute=True,
                gate=approved_gate(),
                config=self.REQUIRED_TRUE_REVIEW_POLICY,
            )

            self.assertEqual(result.action, "blocked")
            self.assertEqual(len(runner.dispatches), 0)
            self.assertIsNotNone(result.unblock_task_id)

    def test_canonical_review_gate_red_without_proof_tag_self_heals_from_task_store_review_approval_and_waits(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            status_root = Path(tmp_dir)
            candidate = auto_integrator.TaskCandidate(
                task_id="ABC-001",
                title="Ready",
                owner="Codex",
                reviewer="Claude",
                branch="task/ABC-001",
                raw_task={"generation": 7, "delivery_binding": {"pr": 44, "head_sha": APPROVED_HEAD}},
            )
            pr = green_pr(number=44)
            pr["statusCheckRollup"].append(
                {"name": auto_integrator.github_review_bridge.CANONICAL_REVIEW_CONTEXT, "conclusion": "FAILURE"}
            )
            runner = FakeRunner(
                pr=pr,
                self_review_error="Can not approve your own pull request",
            )
            shared_policy = {
                "review_gate": {
                    "github_review_bridge_required": True,
                    "github_review_identity": "shared",
                },
                "branch_workflow": self.REQUIRED_TRUE_REVIEW_POLICY["branch_workflow"],
            }

            result = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(
                    status_identity_sha256="d" * 64,
                    command_runtime_sha="b" * 40,
                ),
                runner,
                status_root=status_root,
                execute=True,
                gate=approved_gate(),
                config=shared_policy,
            )

            approve_ref = (
                f"refs/tags/"
                f"{auto_integrator.github_review_bridge.review_proof_tag_name(decision='approve', head_sha=APPROVED_HEAD)}"
            )
            self.assertEqual(result.action, "waiting")
            self.assertIn("published approve proof", result.detail)
            self.assertIn("by Claude", result.detail)
            self.assertIsNone(result.unblock_task_id)
            self.assertEqual(len(runner.reviews), 1)
            self.assertEqual(runner.reviews[0]["state"], "COMMENTED")
            self.assertIn("actor=Claude", runner.reviews[0]["body"])
            self.assertIn(approve_ref, runner.tag_payloads)
            self.assertEqual(len(runner.dispatches), 1)
            self.assertEqual(
                runner.dispatches[0]["inputs"],
                {"head_ref": "task/ABC-001", "head_sha": APPROVED_HEAD},
            )
            self.assertEqual(
                list((status_root / auto_integrator.UNBLOCK_REQUEST_INBOX).glob("*.json")),
                [],
            )

    def test_canonical_review_gate_red_without_proof_tag_refuses_without_independent_reviewer_approval_or_with_reopen_tag(
        self,
    ) -> None:
        approve_ref = (
            f"refs/tags/"
            f"{auto_integrator.github_review_bridge.review_proof_tag_name(decision='approve', head_sha=APPROVED_HEAD)}"
        )
        reopen_ref = (
            f"refs/tags/"
            f"{auto_integrator.github_review_bridge.review_proof_tag_name(decision='reopen', head_sha=APPROVED_HEAD)}"
        )

        # Refusal 1: No task-store exact-head approval by a reviewer different from the owner
        # (both operator_accepted_gate without an independent reviewer approval, and self-owned merge_then_review / same owner==reviewer).
        for subcase, candidate, gate in (
            (
                "operator_accepted_without_reviewer_approval",
                auto_integrator.TaskCandidate(
                    task_id="ABC-001",
                    title="Ready",
                    owner="Codex",
                    reviewer="Claude",
                    branch="task/ABC-001",
                    raw_task={"generation": 7, "delivery_binding": {"pr": 44, "head_sha": APPROVED_HEAD}},
                ),
                operator_accepted_gate(),
            ),
            (
                "merge_then_review_same_owner_and_reviewer",
                auto_integrator.TaskCandidate(
                    task_id="ABC-001",
                    title="Ready",
                    owner="Codex",
                    reviewer="Codex",
                    branch="task/ABC-001",
                    raw_task={
                        "generation": 7,
                        "status": "in_progress",
                        "owner": "Codex",
                        "reviewer": "Codex",
                        "merge_policy": "merge_then_review",
                        "delivery_binding": {"pr": 44, "head_sha": APPROVED_HEAD},
                    },
                ),
                auto_integrator.ReviewGate(
                    state={
                        "tasks": [
                            {
                                "id": "ABC-001",
                                "title": "Ready",
                                "status": "in_progress",
                                "owner": "Codex",
                                "reviewer": "Codex",
                                "merge_policy": "merge_then_review",
                            }
                        ]
                    },
                    events=[],
                ),
            ),
        ):
            with self.subTest(refusal=subcase), tempfile.TemporaryDirectory() as tmp_dir:
                status_root = Path(tmp_dir)
                pr = green_pr(number=44)
                pr["statusCheckRollup"].append(
                    {"name": auto_integrator.github_review_bridge.CANONICAL_REVIEW_CONTEXT, "conclusion": "FAILURE"}
                )
                runner = FakeRunner(pr=pr)
                result = auto_integrator.integrate_candidate(
                    candidate,
                    auto_integrator.Settings(
                        status_identity_sha256="d" * 64,
                        command_runtime_sha="b" * 40,
                    ),
                    runner,
                    status_root=status_root,
                    execute=True,
                    gate=gate,
                    config=self.REQUIRED_TRUE_REVIEW_POLICY,
                )
                self.assertEqual(runner.reviews, [])
                self.assertNotIn(approve_ref, runner.tag_payloads)
                self.assertEqual(len(runner.dispatches), 0)
                if subcase == "operator_accepted_without_reviewer_approval":
                    self.assertEqual(result.action, "waiting")
                    self.assertIsNone(result.unblock_task_id)
                else:
                    self.assertEqual(result.action, "blocked")
                    self.assertIsNotNone(result.unblock_task_id)

        # Refusal 2: Reopen tag exists for the exact head (even when TaskStore holds approved_gate)
        with self.subTest(refusal="reopen_tag_exists"), tempfile.TemporaryDirectory() as tmp_dir:
            status_root = Path(tmp_dir)
            candidate = auto_integrator.TaskCandidate(
                task_id="ABC-001",
                title="Ready",
                owner="Codex",
                reviewer="Claude",
                branch="task/ABC-001",
                raw_task={"generation": 7, "delivery_binding": {"pr": 44, "head_sha": APPROVED_HEAD}},
            )
            pr = green_pr(number=44)
            pr["statusCheckRollup"].append(
                {"name": auto_integrator.github_review_bridge.CANONICAL_REVIEW_CONTEXT, "conclusion": "FAILURE"}
            )
            runner = FakeRunner(pr=pr)
            runner.tag_payloads[reopen_ref] = {
                "ref": reopen_ref,
                "object": {"sha": APPROVED_HEAD, "type": "commit"},
            }
            result = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(
                    status_identity_sha256="d" * 64,
                    command_runtime_sha="b" * 40,
                ),
                runner,
                status_root=status_root,
                execute=True,
                gate=approved_gate(),
                config=self.REQUIRED_TRUE_REVIEW_POLICY,
            )
            self.assertEqual(result.action, "blocked")
            self.assertEqual(runner.reviews, [])
            self.assertNotIn(approve_ref, runner.tag_payloads)
            self.assertEqual(len(runner.dispatches), 0)
            self.assertIsNotNone(result.unblock_task_id)

    def test_end_to_end_shared_identity_approval_to_proof_tag_dispatch_and_merge_across_pantheon_and_execute_plans(
        self,
    ) -> None:
        shared_policy = {
            "review_gate": {
                "github_review_bridge_required": True,
                "github_review_identity": "shared",
            },
            "branch_workflow": {
                "task_pr": {
                    "required_status_checks": [
                        "Commit trailers",
                        "Runtime mirror guard",
                        "Smoke acceptance",
                        "Service suites",
                        "Pantheon canonical review gate",
                    ]
                }
            },
        }
        cases = (
            (
                "pantheon",
                "ajoe734/pantheon",
                "ABC-001",
                44,
                green_pr(number=44, task_id="ABC-001"),
            ),
            (
                "execute_plans",
                "ajoe734/execute-plans",
                "FE-001",
                99,
                {
                    **green_ep_pr(number=99, task_id="FE-001"),
                    "statusCheckRollup": [
                        {"name": "Commit trailers", "conclusion": "SUCCESS", "status": "COMPLETED"},
                        {"name": "Runtime mirror guard", "conclusion": "SUCCESS", "status": "COMPLETED"},
                        {"name": "Smoke acceptance", "state": "SUCCESS"},
                        {"name": "Service suites", "conclusion": "SUCCESS", "status": "COMPLETED"},
                    ],
                },
            ),
        )
        for repo_id, repo_slug, task_id, pr_num, initial_pr in cases:
            with self.subTest(repository=repo_slug), tempfile.TemporaryDirectory() as tmp_dir:
                repo_root = Path(tmp_dir) / repo_id
                repo_root.mkdir()
                candidate = auto_integrator.TaskCandidate(
                    task_id=task_id,
                    title=f"Product task in {repo_slug}",
                    owner="Codex",
                    reviewer="Claude",
                    branch=f"task/{task_id}",
                    repository_id=repo_id,
                    repository_slug=repo_slug,
                    repository_root=repo_root,
                    target_branch="dev",
                )
                base_rollup = [
                    item
                    for item in initial_pr["statusCheckRollup"]
                    if item.get("name")
                    != auto_integrator.github_review_bridge.CANONICAL_REVIEW_CONTEXT
                ]
                pr = dict(initial_pr)
                pr["url"] = f"https://github.com/{repo_slug}/pull/{pr_num}"
                pr["statusCheckRollup"] = list(base_rollup) + [
                    {
                        "name": auto_integrator.github_review_bridge.CANONICAL_REVIEW_CONTEXT,
                        "state": "FAILURE",
                        "isRequired": True,
                    }
                ]
                runner = FakeRunner(
                    pr=pr,
                    origin_remote_slug=repo_slug,
                    git_head=APPROVED_HEAD,
                    self_review_error="Can not approve your own pull request",
                )
                gate = approved_gate(task_id=task_id, pr_number=pr_num)

                # Step 1: Shared-mode approval publishes COMMENTED review, proof tag, and dispatches workflow;
                # integrator waits while the gate check is still not green.
                first_result = auto_integrator.integrate_candidate(
                    candidate,
                    auto_integrator.Settings(smoke_commands=()),
                    runner,
                    execute=True,
                    gate=gate,
                    config=shared_policy,
                )
                approve_ref = (
                    f"refs/tags/"
                    f"{auto_integrator.github_review_bridge.review_proof_tag_name(decision='approve', head_sha=APPROVED_HEAD)}"
                )
                self.assertEqual(first_result.action, "waiting")
                self.assertEqual(len(runner.reviews), 1)
                self.assertEqual(runner.reviews[0]["state"], "COMMENTED")
                self.assertIn(approve_ref, runner.tag_payloads)
                self.assertEqual(len(runner.dispatches), 1)
                self.assertEqual(
                    runner.dispatches[0]["inputs"],
                    {"head_ref": f"task/{task_id}", "head_sha": APPROVED_HEAD},
                )
                self.assertFalse(
                    any(
                        cmd[:4] == ["gh", "api", "--method", "PUT"] and "/merge" in " ".join(cmd)
                        for cmd in runner.commands
                    )
                )

                # Step 2: Dispatched gate workflow evaluates the pushed proof tag and reports green check.
                json_runner = auto_integrator.GitHubJsonCommandRunner(runner, root=repo_root)
                gate_payload = auto_integrator.canonical_review_gate_ci.build_status_payload(
                    repository=repo_slug,
                    head_ref=f"task/{task_id}",
                    head_sha=APPROVED_HEAD,
                    lookup=auto_integrator.make_integrator_tag_lookup(json_runner),
                )
                self.assertEqual(gate_payload["state"], "success")
                runner.pr["statusCheckRollup"] = list(base_rollup) + [
                    {
                        "name": gate_payload["context"],
                        "state": gate_payload["state"].upper(),
                        "isRequired": True,
                    }
                ]

                # Step 3: Once the gate check is green, the integrator merges the PR.
                second_result = auto_integrator.integrate_candidate(
                    candidate,
                    auto_integrator.Settings(smoke_commands=()),
                    runner,
                    execute=True,
                    gate=gate,
                    config=shared_policy,
                )
                self.assertEqual(second_result.action, "merged")
                self.assertEqual(runner.pr["state"], "MERGED")

    def test_canonical_review_gate_red_with_opposing_reopen_tag_opens_ci_red(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            status_root = Path(tmp_dir)
            candidate = auto_integrator.TaskCandidate(
                task_id="ABC-001",
                title="Ready",
                owner="Codex",
                reviewer="Claude",
                branch="task/ABC-001",
                raw_task={"generation": 7, "delivery_binding": {"pr": 44, "head_sha": APPROVED_HEAD}},
            )
            pr = green_pr(number=44)
            pr["statusCheckRollup"].append(
                {"name": auto_integrator.github_review_bridge.CANONICAL_REVIEW_CONTEXT, "conclusion": "FAILURE"}
            )
            runner = FakeRunner(pr=pr)
            approve_ref = f"refs/tags/{auto_integrator.github_review_bridge.review_proof_tag_name(decision='approve', head_sha=APPROVED_HEAD)}"
            reopen_ref = f"refs/tags/{auto_integrator.github_review_bridge.review_proof_tag_name(decision='reopen', head_sha=APPROVED_HEAD)}"
            runner.tag_payloads[approve_ref] = {"ref": approve_ref, "object": {"sha": APPROVED_HEAD, "type": "commit"}}
            runner.tag_payloads[reopen_ref] = {"ref": reopen_ref, "object": {"sha": APPROVED_HEAD, "type": "commit"}}

            result = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(
                    status_identity_sha256="d" * 64,
                    command_runtime_sha="b" * 40,
                ),
                runner,
                status_root=status_root,
                execute=True,
                gate=approved_gate(),
                config=self.REQUIRED_TRUE_REVIEW_POLICY,
            )

            self.assertEqual(result.action, "blocked")
            self.assertEqual(len(runner.dispatches), 0)
            self.assertIsNotNone(result.unblock_task_id)

    def test_review_gate_dispatch_error_does_not_block_candidate(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        pr = green_pr(number=44)
        pr["statusCheckRollup"].append(
            {"name": auto_integrator.github_review_bridge.CANONICAL_REVIEW_CONTEXT, "conclusion": "FAILURE"}
        )
        runner = FakeRunner(pr=pr)
        tag_ref = f"refs/tags/{auto_integrator.github_review_bridge.review_proof_tag_name(decision='approve', head_sha=APPROVED_HEAD)}"
        runner.tag_payloads[tag_ref] = {"ref": tag_ref, "object": {"sha": APPROVED_HEAD, "type": "commit"}}

        with mock.patch.object(
            auto_integrator.github_review_bridge,
            "_dispatch_canonical_review_gate_workflow",
            side_effect=auto_integrator.github_review_bridge.GitHubReviewBridgeError("API down"),
        ):
            result = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(),
                runner,
                execute=True,
                gate=approved_gate(),
                config=self.REQUIRED_TRUE_REVIEW_POLICY,
            )

        self.assertEqual(result.action, "waiting")
        self.assertIn("failed to re-dispatch workflow", result.detail)
        self.assertIn("API down", result.detail)
        self.assertNotIn("re-dispatched workflow", result.detail)

    def test_canonical_review_gate_red_with_malformed_reopen_tag_waits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            status_root = Path(tmp_dir)
            candidate = auto_integrator.TaskCandidate(
                task_id="ABC-001",
                title="Ready",
                owner="Codex",
                reviewer="Claude",
                branch="task/ABC-001",
                raw_task={"generation": 7, "delivery_binding": {"pr": 44, "head_sha": APPROVED_HEAD}},
            )
            pr = green_pr(number=44)
            pr["statusCheckRollup"].append(
                {"name": auto_integrator.github_review_bridge.CANONICAL_REVIEW_CONTEXT, "conclusion": "FAILURE"}
            )
            runner = FakeRunner(pr=pr)
            approve_ref = f"refs/tags/{auto_integrator.github_review_bridge.review_proof_tag_name(decision='approve', head_sha=APPROVED_HEAD)}"
            reopen_ref = f"refs/tags/{auto_integrator.github_review_bridge.review_proof_tag_name(decision='reopen', head_sha=APPROVED_HEAD)}"
            runner.tag_payloads[approve_ref] = {"ref": approve_ref, "object": {"sha": APPROVED_HEAD, "type": "commit"}}
            # Malformed reopen tag: object has unsupported type
            runner.tag_payloads[reopen_ref] = {"ref": reopen_ref, "object": {"sha": APPROVED_HEAD, "type": "blob"}}

            result = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(
                    status_identity_sha256="d" * 64,
                    command_runtime_sha="b" * 40,
                ),
                runner,
                status_root=status_root,
                execute=True,
                gate=approved_gate(),
                config=self.REQUIRED_TRUE_REVIEW_POLICY,
            )

            self.assertEqual(result.action, "waiting")
            self.assertEqual(len(runner.dispatches), 0)
            self.assertIsNone(result.unblock_task_id)

    def test_canonical_review_gate_red_with_reopen_api_error_waits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            status_root = Path(tmp_dir)
            candidate = auto_integrator.TaskCandidate(
                task_id="ABC-001",
                title="Ready",
                owner="Codex",
                reviewer="Claude",
                branch="task/ABC-001",
                raw_task={"generation": 7, "delivery_binding": {"pr": 44, "head_sha": APPROVED_HEAD}},
            )
            pr = green_pr(number=44)
            pr["statusCheckRollup"].append(
                {"name": auto_integrator.github_review_bridge.CANONICAL_REVIEW_CONTEXT, "conclusion": "FAILURE"}
            )
            runner = FakeRunner(pr=pr)
            approve_ref = f"refs/tags/{auto_integrator.github_review_bridge.review_proof_tag_name(decision='approve', head_sha=APPROVED_HEAD)}"
            reopen_ref = f"refs/tags/{auto_integrator.github_review_bridge.review_proof_tag_name(decision='reopen', head_sha=APPROVED_HEAD)}"
            runner.tag_payloads[approve_ref] = {"ref": approve_ref, "object": {"sha": APPROVED_HEAD, "type": "commit"}}

            original_run = runner.run
            def run_with_reopen_api_error(cmd, *args, **kwargs):
                if any("git/refs/tags/" in str(arg) and "reopen" in str(arg) for arg in cmd):
                    raise auto_integrator.CommandFailure(cmd, 1, output="API 500 Internal Server Error")
                return original_run(cmd, *args, **kwargs)

            runner.run = run_with_reopen_api_error

            result = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(
                    status_identity_sha256="d" * 64,
                    command_runtime_sha="b" * 40,
                ),
                runner,
                status_root=status_root,
                execute=True,
                gate=approved_gate(),
                config=self.REQUIRED_TRUE_REVIEW_POLICY,
            )

            self.assertEqual(result.action, "waiting")
            self.assertEqual(len(runner.dispatches), 0)
            self.assertIsNone(result.unblock_task_id)


class GateOnlyRedSourceReturnTests(unittest.TestCase):
    """A red canonical gate alone is no reason to hand a candidate back."""

    CONFIG = {
        "review_gate": {"github_review_bridge_required": True},
        "branch_workflow": {
            "task_pr": {
                "required_status_checks": [
                    "Commit trailers",
                    "Runtime mirror guard",
                    "Smoke acceptance",
                    "Pantheon canonical review gate",
                ]
            }
        },
    }

    @staticmethod
    def _ref(kind: str) -> str:
        bridge = auto_integrator.github_review_bridge
        if kind == "operator":
            name = bridge.operator_acceptance_proof_tag_name(head_sha=APPROVED_HEAD)
        else:
            name = bridge.review_proof_tag_name(decision=kind, head_sha=APPROVED_HEAD)
        return f"refs/tags/{name}"

    @staticmethod
    def _runner() -> FakeRunner:
        pr = green_pr(number=44)
        pr["statusCheckRollup"][-1] = {
            "name": "Pantheon canonical review gate",
            "state": "FAILURE",
        }
        return FakeRunner(pr=pr)

    @staticmethod
    def _fail_lookup(runner: FakeRunner, ref: str) -> None:
        endpoint = "git/refs/tags/" + auto_integrator.quote(ref[len("refs/tags/"):], safe="")
        original_run = runner.run

        def run(args, **kwargs):
            if any(str(arg).endswith(endpoint) for arg in args):
                raise auto_integrator.CommandFailure(args, 1, "HTTP 502 Bad Gateway")
            return original_run(args, **kwargs)

        runner.run = run

    def _integrate(self, runner, status_root, *, gate=None):
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
            raw_task={"generation": 7, "delivery_binding": {"pr": 44, "head_sha": APPROVED_HEAD}},
        )
        return auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(
                status_identity_sha256="d" * 64,
                command_runtime_sha="b" * 40,
            ),
            runner,
            status_root=status_root,
            execute=True,
            gate=gate or approved_gate(),
            config=self.CONFIG,
        )

    def _assert_held(self, runner, status_root, result) -> None:
        self.assertEqual(result.action, "waiting", result.detail)
        self.assertIsNone(result.unblock_task_id)
        self.assertEqual(list((status_root / auto_integrator.UNBLOCK_REQUEST_INBOX).glob("*.json")), [])
        self.assertFalse(any(command[:3] == ["gh", "pr", "merge"] for command in runner.commands))
        self.assertFalse(
            any("/merge" in arg for command in runner.commands for arg in command)
        )

    def test_uncertain_proof_tag_lookup_waits_with_reason(self) -> None:
        for kind in ("approve", "operator-accept", "reopen"):
            tag_kind = "operator" if kind == "operator-accept" else kind
            ref = self._ref(tag_kind)
            for failure, reason in (("api_error", "HTTP 502"), ("malformed", "ref mismatch")):
                with self.subTest(ref=kind, failure=failure), tempfile.TemporaryDirectory() as tmp:
                    runner = self._runner()
                    if failure == "api_error":
                        self._fail_lookup(runner, ref)
                    else:
                        runner.tag_payloads[ref] = {}
                    result = self._integrate(runner, Path(tmp))
                    self._assert_held(runner, Path(tmp), result)
                    self.assertIn(failure, result.detail)
                    self.assertIn(reason, result.detail)
                    self.assertEqual(runner.reviews, [])
                    self.assertEqual(runner.dispatches, [])

    def test_uncertain_reopen_lookup_beside_valid_approve_proof_waits(self) -> None:
        runner = self._runner()
        approve = self._ref("approve")
        runner.tag_payloads[approve] = {"ref": approve, "object": {"sha": APPROVED_HEAD, "type": "commit"}}
        self._fail_lookup(runner, self._ref("reopen"))
        with tempfile.TemporaryDirectory() as tmp:
            result = self._integrate(runner, Path(tmp))
            self._assert_held(runner, Path(tmp), result)
        self.assertEqual(runner.dispatches, [])

    def test_accepted_head_without_reviewer_approval_waits(self) -> None:
        runner = self._runner()
        with tempfile.TemporaryDirectory() as tmp:
            result = self._integrate(runner, Path(tmp), gate=operator_accepted_gate())
            self._assert_held(runner, Path(tmp), result)
        self.assertIn("no independent reviewer approval", result.detail)
        self.assertEqual(runner.reviews, [])
        self.assertEqual(runner.dispatches, [])

    def test_valid_reopen_proof_returns_source_despite_other_lookup_error(self) -> None:
        runner = self._runner()
        reopen = self._ref("reopen")
        runner.tag_payloads[reopen] = {"ref": reopen, "object": {"sha": APPROVED_HEAD, "type": "commit"}}
        self._fail_lookup(runner, self._ref("approve"))
        with tempfile.TemporaryDirectory() as tmp:
            result = self._integrate(runner, Path(tmp))
        self.assertEqual(result.action, "blocked")
        self.assertIsNotNone(result.unblock_task_id)

    def test_recovered_lookup_resumes_on_the_same_head(self) -> None:
        runner = self._runner()
        healthy_run = runner.run
        self._fail_lookup(runner, self._ref("approve"))
        with tempfile.TemporaryDirectory() as tmp:
            first = self._integrate(runner, Path(tmp))
            self._assert_held(runner, Path(tmp), first)
            runner.run = healthy_run
            second = self._integrate(runner, Path(tmp))
            self._assert_held(runner, Path(tmp), second)
        self.assertIn("published approve proof", second.detail)
        self.assertEqual(
            [dispatch["inputs"]["head_sha"] for dispatch in runner.dispatches],
            [APPROVED_HEAD],
        )


class GitHubApiQuotaBudgetTests(unittest.TestCase):
    """Tests for single-query PR fetch, targeted enrichment, and bounded ETag cache."""

    def _candidate(
        self,
        task_id: str = "ABC-001",
        *,
        generation: int = 1,
        repo_slug: str = "ajoe734/pantheon",
        target_branch: str = "dev",
        owner: str = "Codex",
        reviewer: str = "Claude",
    ) -> auto_integrator.TaskCandidate:
        return auto_integrator.TaskCandidate(
            task_id=task_id,
            title="Quota budget test task",
            owner=owner,
            reviewer=reviewer,
            branch=f"task/{task_id}",
            repository_slug=repo_slug,
            target_branch=target_branch,
            raw_task={
                "status": "review_approved",
                "generation": generation,
                "delivery_binding": {"pr": 44, "head_sha": APPROVED_HEAD, "base": target_branch},
            },
        )

    @staticmethod
    def _rest_response_for_pr(
        command: Sequence[str], pr_obj: Mapping[str, Any], *, etag_tag: str = "v1"
    ) -> Any:
        endpoint = str(command[-1])
        if "/check-runs" in endpoint:
            runs = []
            for item in pr_obj.get("statusCheckRollup") or []:
                if not isinstance(item, Mapping):
                    continue
                typename = str(item.get("__typename") or "")
                if typename == "StatusContext" or ("context" in item and typename != "CheckRun"):
                    continue
                runs.append(
                    {
                        "name": str(item.get("name") or ""),
                        "status": str(item.get("status") or "").lower() or "completed",
                        "conclusion": str(item.get("conclusion") or "").lower() or None,
                    }
                )
            body = {"total_count": len(runs), "check_runs": runs}
            return completed(
                command,
                stdout=f'HTTP/2.0 200 OK\nEtag: "{etag_tag}-checks"\n\n{json.dumps(body)}',
                returncode=0,
            )
        if "/status" in endpoint:
            statuses = []
            for item in pr_obj.get("statusCheckRollup") or []:
                if not isinstance(item, Mapping):
                    continue
                typename = str(item.get("__typename") or "")
                if typename == "StatusContext" or ("context" in item and typename != "CheckRun"):
                    statuses.append(
                        {
                            "context": str(item.get("context") or item.get("name") or ""),
                            "state": str(item.get("state") or item.get("conclusion") or "").lower(),
                        }
                    )
            body = {"statuses": statuses}
            return completed(
                command,
                stdout=f'HTTP/2.0 200 OK\nEtag: "{etag_tag}-status"\n\n{json.dumps(body)}',
                returncode=0,
            )
        body = [
            {
                "number": pr_obj.get("number"),
                "state": str(pr_obj.get("state") or "OPEN").lower(),
                "draft": bool(pr_obj.get("isDraft")),
                "auto_merge": pr_obj.get("autoMergeRequest"),
                "head": {
                    "sha": pr_obj.get("headRefOid"),
                    "ref": pr_obj.get("headRefName"),
                },
                "base": {"ref": pr_obj.get("baseRefName")},
            }
        ]
        return completed(
            command,
            stdout=f'HTTP/2.0 200 OK\nEtag: "{etag_tag}-pulls"\n\n{json.dumps(body)}',
            returncode=0,
        )

    def test_fetch_pr_for_task_always_uses_number_list_plus_pr_view(self) -> None:
        self.assertFalse(hasattr(auto_integrator, "_pr_list_item_needs_view"))
        self.assertFalse(hasattr(auto_integrator, "PR_LIST_ROLLUP_PAGE_SIZE"))
        pr = green_pr(number=44)
        pr["url"] = "https://github.com/ajoe734/pantheon/pull/44"
        pr["state"] = "OPEN"
        merged_pr = {**pr, "state": "MERGED"}

        for label, kwargs in (
            ("normal", {"bypass_cache": False}),
            ("bypass_cache", {"bypass_cache": True}),
            ("merged", {"state": "merged"}),
        ):
            with self.subTest(mode=label):
                runner = FakeRunner(pr=pr, merged_pr=merged_pr)
                fetched = auto_integrator.fetch_pr_for_task(
                    self._candidate(), auto_integrator.Settings(), runner, **kwargs
                )
                assert fetched is not None
                self.assertEqual(fetched["number"], 44)
                list_cmds = [c for c in runner.commands if c[:3] == ["gh", "pr", "list"]]
                view_cmds = [c for c in runner.commands if c[:3] == ["gh", "pr", "view"]]
                self.assertEqual(len(list_cmds), 1)
                self.assertEqual(list_cmds[0][list_cmds[0].index("--json") + 1], "number")
                self.assertEqual(list_cmds[0][list_cmds[0].index("--limit") + 1], "10")
                self.assertEqual(len(view_cmds), 1)
                self.assertEqual(view_cmds[0][3], "44")
                self.assertEqual(
                    view_cmds[0][view_cmds[0].index("--json") + 1],
                    auto_integrator.PR_DETAIL_FIELDS,
                )

    def test_pre_merge_revalidation_refuses_omitted_isdraft_and_automerge_fields(self) -> None:
        """Finding 1: pre-merge pr view returning unsafe or incomplete metadata refuses merge."""
        candidate = self._candidate()
        full_green = green_pr(number=44)
        full_green["url"] = "https://github.com/ajoe734/pantheon/pull/44"
        omitted_list = {
            k: v for k, v in full_green.items() if k not in {"isDraft", "autoMergeRequest"}
        }
        view_shows_unsafe = {
            **full_green,
            "isDraft": True,
            "autoMergeRequest": {"enabledAt": "2026-12-27T01:00:00Z"},
        }

        class RevalOmitRunner(FakeRunner):
            def __init__(self) -> None:
                super().__init__(pr=full_green)
                self.view_calls = 0

            def run(self, args: Sequence[str], **kwargs: Any):  # type: ignore[override]
                command = [str(arg) for arg in args]
                if command[:3] == ["gh", "pr", "list"]:
                    self.commands.append(command)
                    return completed(command, stdout=json.dumps([{"number": 44}]))
                if command[:3] == ["gh", "pr", "view"]:
                    self.commands.append(command)
                    self.view_calls += 1
                    payload = full_green if self.view_calls == 1 else view_shows_unsafe
                    return completed(command, stdout=json.dumps(payload))
                return super().run(args, **kwargs)

        runner = RevalOmitRunner()
        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(smoke_commands=("true",)),
            runner,
            execute=True,
            gate=approved_gate(),
        )
        self.assertEqual(result.action, "blocked")
        list_cmds = [c for c in runner.commands if c[:3] == ["gh", "pr", "list"]]
        self.assertEqual(len(list_cmds), 2)
        for cmd in list_cmds:
            self.assertEqual(cmd[cmd.index("--json") + 1], "number")
        self.assertEqual(sum(1 for c in runner.commands if c[:3] == ["gh", "pr", "view"]), 2)
        self.assertFalse(any(c[:4] == ["gh", "api", "--method", "PUT"] for c in runner.commands))

        # pr view omits isDraft/autoMergeRequest -> still refused!
        class AlwaysIncompleteRunner(FakeRunner):
            def run(self, args: Sequence[str], **kwargs: Any):  # type: ignore[override]
                command = [str(arg) for arg in args]
                if command[:3] == ["gh", "pr", "list"]:
                    self.commands.append(command)
                    return completed(command, stdout=json.dumps([{"number": 44}]))
                if command[:3] == ["gh", "pr", "view"]:
                    self.commands.append(command)
                    return completed(command, stdout=json.dumps(omitted_list))
                return super().run(args, **kwargs)

        inc_runner = AlwaysIncompleteRunner(pr=omitted_list)
        inc_result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(smoke_commands=("true",)),
            inc_runner,
            execute=True,
            gate=approved_gate(),
        )
        self.assertEqual(inc_result.action, "blocked")
        self.assertIn("incomplete", inc_result.detail)
        self.assertFalse(any(c[:4] == ["gh", "api", "--method", "PUT"] for c in inc_runner.commands))

        # Direct revalidate_before_merge refuses missing mergeStateStatus or non-OPEN state
        # using only canonical unblock_contract.REASONS values.
        for bad_override, expected_reason in (
            ({"mergeStateStatus": ""}, "final-pr-refresh-failed"),
            ({"state": ""}, "final-pr-refresh-failed"),
            ({"state": "CLOSED"}, "final-pr-missing"),
            ({"isDraft": "false"}, "final-pr-refresh-failed"),
        ):
            with self.subTest(bad_override=bad_override):
                bad_pr = {**full_green, **bad_override}
                with mock.patch.object(auto_integrator, "fetch_pr_for_task", return_value=bad_pr):
                    with self.assertRaises(auto_integrator.FinalMergeRevalidationError) as ctx:
                        auto_integrator.revalidate_before_merge(
                            candidate,
                            auto_integrator.Settings(),
                            FakeRunner(pr=bad_pr),
                            root=auto_integrator.ROOT,
                            status_root=auto_integrator.ROOT,
                            canonical_state_file=None,
                            prior_gate=approved_gate(),
                            prior_decision=approved_gate().decide(
                                candidate, full_green, auto_integrator.Settings()
                            ),
                            prior_pr_number=44,
                            config={},
                        )
                    self.assertEqual(ctx.exception.reason, expected_reason)
                    self.assertIn(
                        ctx.exception.reason, auto_integrator.unblock_contract.REASONS
                    )

        # End-to-end integrate_candidate publishes a durable unblock request without
        # ValueError from unblock_contract.validate_reason.
        for bad_override, expected_reason in (
            ({"state": "CLOSED"}, "final-pr-missing"),
            ({"mergeStateStatus": ""}, "final-pr-refresh-failed"),
        ):
            with self.subTest(unblock_override=bad_override), tempfile.TemporaryDirectory() as tmp:
                status_root = Path(tmp)
                bad_pr = {**full_green, **bad_override}

                class RevalBadRunner(FakeRunner):
                    def __init__(self) -> None:
                        super().__init__(pr=full_green)
                        self.view_calls = 0

                    def run(self, args: Sequence[str], **kwargs: Any):  # type: ignore[override]
                        command = [str(arg) for arg in args]
                        if command[:3] == ["gh", "pr", "list"]:
                            self.commands.append(command)
                            return completed(command, stdout=json.dumps([{"number": 44}]))
                        if command[:3] == ["gh", "pr", "view"]:
                            self.commands.append(command)
                            self.view_calls += 1
                            payload = full_green if self.view_calls == 1 else bad_pr
                            return completed(command, stdout=json.dumps(payload))
                        return super().run(args, **kwargs)

                bad_runner = RevalBadRunner()
                bad_result = auto_integrator.integrate_candidate(
                    candidate,
                    auto_integrator.Settings(
                        smoke_commands=("true",),
                        status_identity_sha256="d" * 64,
                        command_runtime_sha="b" * 40,
                    ),
                    bad_runner,
                    execute=True,
                    open_unblock=True,
                    gate=approved_gate(),
                    status_root=status_root,
                )
                self.assertEqual(bad_result.action, "blocked")
                self.assertEqual(
                    bad_result.unblock_task_id,
                    auto_integrator.unblock_task_id(candidate, expected_reason),
                )
                self.assertFalse(
                    any(c[:4] == ["gh", "api", "--method", "PUT"] for c in bad_runner.commands)
                )

    def test_fetch_pr_for_task_preserves_ambiguous_prs_and_uses_pr_view(self) -> None:
        pr = green_pr(number=44)
        pr2 = green_pr(number=45)

        class MultiRunner(FakeRunner):
            def run(self, args: Sequence[str], **kwargs: Any):  # type: ignore[override]
                command = [str(arg) for arg in args]
                if command[:3] == ["gh", "pr", "list"]:
                    self.commands.append(command)
                    return completed(command, stdout=json.dumps([{"number": pr["number"]}, {"number": pr2["number"]}]))
                return super().run(args, **kwargs)

        multi_runner = MultiRunner(pr=pr)
        with self.assertRaises(auto_integrator.AmbiguousPullRequests):
            auto_integrator.fetch_pr_for_task(
                self._candidate(), auto_integrator.Settings(), multi_runner
            )
        self.assertEqual(sum(1 for c in multi_runner.commands if c[:3] == ["gh", "pr", "view"]), 0)

        # Single-item listing [{"number": 44}] uses pr list --json number + gh pr view --json PR_DETAIL_FIELDS.
        fallback_runner = FakeRunner(pr=pr)
        fetched = auto_integrator.fetch_pr_for_task(
            self._candidate(), auto_integrator.Settings(), fallback_runner
        )
        assert fetched is not None
        self.assertEqual(fetched["number"], 44)
        list_cmd = next(c for c in fallback_runner.commands if c[:3] == ["gh", "pr", "list"])
        view_cmd = next(c for c in fallback_runner.commands if c[:3] == ["gh", "pr", "view"])
        self.assertEqual(list_cmd[list_cmd.index("--json") + 1], "number")
        self.assertEqual(view_cmd[view_cmd.index("--json") + 1], auto_integrator.PR_DETAIL_FIELDS)
        self.assertEqual(sum(1 for c in fallback_runner.commands if c[:3] == ["gh", "pr", "view"]), 1)

    def test_targeted_enrichment_skips_graphql_without_diagnostic_candidate(self) -> None:
        pr = green_pr(number=44)
        pr["url"] = "https://github.com/ajoe734/pantheon/pull/44"
        pr["statusCheckRollup"] = [
            {
                "__typename": "CheckRun",
                "name": "Smoke acceptance",
                "workflowName": "Branch CI Gate",
                "status": "IN_PROGRESS",
                "conclusion": "",
            },
            {
                "__typename": "CheckRun",
                "name": "Classify docs-only change",
                "workflowName": "Branch CI Gate",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
            },
        ]
        runner = FakeRunner(pr=pr)
        enriched = auto_integrator.enrich_pr_status_rollup(
            pr, runner, require_diagnostic_candidate=True
        )
        self.assertIsNotNone(enriched)
        self.assertFalse(any(c[:3] == ["gh", "api", "graphql"] for c in runner.commands))

        # Failing/cancelled diagnostic candidate still triggers GraphQL.
        pr_diag = {
            **pr,
            "statusCheckRollup": [
                {
                    "__typename": "CheckRun",
                    "name": "Classify docs-only change",
                    "workflowName": "Branch CI Gate",
                    "status": "COMPLETED",
                    "conclusion": "CANCELLED",
                }
            ],
        }
        diag_runner = FakeRunner(
            pr=pr_diag,
            requiredness_nodes=[
                {"__typename": "CheckRun", "name": "Classify docs-only change", "isRequired": False}
            ],
        )
        enriched_diag = auto_integrator.enrich_pr_status_rollup(
            pr_diag, diag_runner, require_diagnostic_candidate=True
        )
        assert enriched_diag is not None
        self.assertEqual(enriched_diag["statusCheckRollup"][0]["isRequired"], False)
        self.assertTrue(any(c[:3] == ["gh", "api", "graphql"] for c in diag_runner.commands))

    def test_etag_cache_reuses_waiting_pr_on_304_and_merges_counterexample_9401(self) -> None:
        """Counterexample #9401: pending PR cached with ETags turns green on same SHA and merges."""
        candidate = self._candidate()
        pending_pr = green_pr(number=44)
        pending_pr["url"] = "https://github.com/ajoe734/pantheon/pull/44"
        pending_pr["state"] = "OPEN"
        pending_pr["statusCheckRollup"] = [
            {
                "__typename": "CheckRun",
                "name": "Smoke acceptance",
                "workflowName": "Branch CI Gate",
                "status": "IN_PROGRESS",
                "conclusion": "",
            },
            {
                "__typename": "StatusContext",
                "context": "Pantheon canonical review gate",
                "state": "SUCCESS",
            },
        ]
        passing_pr = green_pr(number=44)
        passing_pr["url"] = "https://github.com/ajoe734/pantheon/pull/44"
        passing_pr["state"] = "OPEN"

        tests_cls = self

        class EtagRunner(FakeRunner):
            def __init__(self, pr_obj: Mapping[str, Any], *, return_304: bool) -> None:
                super().__init__(pr=pr_obj)
                self.return_304 = return_304
                self.current_pr = dict(pr_obj)

            def run(self, args: Sequence[str], **kwargs: Any):  # type: ignore[override]
                command = [str(arg) for arg in args]
                if command[:3] == ["gh", "api", "-i"]:
                    self.commands.append(command)
                    has_inm = "-H" in command
                    if has_inm and self.return_304:
                        return completed(command, stdout="HTTP/2.0 304 Not Modified\n\n", returncode=1)
                    return tests_cls._rest_response_for_pr(
                        command, self.current_pr, etag_tag="v2" if has_inm else "v1"
                    )
                if command[:3] == ["gh", "pr", "list"]:
                    self.commands.append(command)
                    return completed(command, stdout=json.dumps([self.current_pr]))
                return super().run(args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "pr-cache.json"
            clock = [1000.0]
            cache = auto_integrator.PrObservationCache(cache_path, now_fn=lambda: clock[0])

            # Pass 1: pending -> 2pt list (--json number) + view + seeds 3 verified ETags.
            r1 = EtagRunner(pending_pr, return_304=False)
            res1 = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(),
                r1,
                execute=False,
                gate=approved_gate(),
                observation_cache=cache,
            )
            self.assertEqual(res1.action, "waiting")
            r1_lists = [c for c in r1.commands if c[:3] == ["gh", "pr", "list"]]
            self.assertEqual(len(r1_lists), 1)
            self.assertEqual(r1_lists[0][r1_lists[0].index("--json") + 1], "number")
            self.assertEqual(sum(1 for c in r1.commands if c[:3] == ["gh", "pr", "view"]), 1)
            cache.save()
            self.assertTrue(cache_path.is_file())

            # Pass 2: unchanged (3x HTTP 304) -> ZERO gh pr list / view / graphql calls!
            clock[0] += 300.0
            cache2 = auto_integrator.PrObservationCache(cache_path, now_fn=lambda: clock[0])
            r2 = EtagRunner(pending_pr, return_304=True)
            res2 = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(),
                r2,
                execute=False,
                gate=approved_gate(),
                observation_cache=cache2,
            )
            self.assertEqual(res2.action, "waiting")
            self.assertFalse(any(c[:3] == ["gh", "pr", "list"] for c in r2.commands))
            self.assertFalse(any(c[:3] == ["gh", "pr", "view"] for c in r2.commands))
            self.assertFalse(any(c[:3] == ["gh", "api", "graphql"] for c in r2.commands))
            self.assertEqual(sum(1 for c in r2.commands if c[:3] == ["gh", "api", "-i"]), 3)

            # Pass 3 (#9401): same SHA transitions from pending to green (200 OK instead of 304).
            # Check-runs is probed first, so mismatch short-circuits on 1 REST probe!
            clock[0] += 300.0
            r3 = EtagRunner(passing_pr, return_304=False)
            res3 = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(smoke_commands=("true",)),
                r3,
                execute=True,
                gate=approved_gate(),
                observation_cache=cache2,
            )
            self.assertEqual(res3.action, "merged")
            self.assertEqual(sum(1 for c in r3.commands if c[:3] == ["gh", "api", "-i"]), 1)
            r3_lists = [c for c in r3.commands if c[:3] == ["gh", "pr", "list"]]
            self.assertGreaterEqual(len(r3_lists), 2)
            for cmd in r3_lists:
                self.assertEqual(cmd[cmd.index("--json") + 1], "number")
            self.assertEqual(
                sum(1 for c in r3.commands if c[:3] == ["gh", "pr", "view"]), 2
            )
            self.assertTrue(any(c[:3] == ["gh", "api", "graphql"] for c in r3.commands))
            self.assertIsNone(cache2.get_waiting_entry(candidate))

    def test_etag_seed_race_same_sha_red_and_revocation_fail_closed(self) -> None:
        """Finding 2: REST-vs-GraphQL race refuses seeding; same-SHA red & revocation bypass cache."""
        candidate = self._candidate()
        pending_pr = green_pr(number=44)
        pending_pr["url"] = "https://github.com/ajoe734/pantheon/pull/44"
        pending_pr["statusCheckRollup"] = [
            {
                "__typename": "CheckRun",
                "name": "Smoke acceptance",
                "workflowName": "Branch CI Gate",
                "status": "IN_PROGRESS",
                "conclusion": "",
            },
            {
                "__typename": "StatusContext",
                "context": "Pantheon canonical review gate",
                "state": "SUCCESS",
            },
        ]
        red_pr = {
            **pending_pr,
            "statusCheckRollup": [
                {
                    "__typename": "CheckRun",
                    "name": "Smoke acceptance",
                    "workflowName": "Branch CI Gate",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                },
                {
                    "__typename": "StatusContext",
                    "context": "Pantheon canonical review gate",
                    "state": "SUCCESS",
                },
            ],
        }
        green_on_rest = green_pr(number=44)
        green_on_rest["url"] = "https://github.com/ajoe734/pantheon/pull/44"
        tests_cls = self

        class RaceRunner(FakeRunner):
            def __init__(self, gql_pr: Mapping[str, Any], rest_pr: Mapping[str, Any], *, return_304: bool = False) -> None:
                super().__init__(pr=gql_pr)
                self.gql_pr = gql_pr
                self.rest_pr = rest_pr
                self.return_304 = return_304

            def run(self, args: Sequence[str], **kwargs: Any):  # type: ignore[override]
                command = [str(arg) for arg in args]
                if command[:3] == ["gh", "api", "-i"]:
                    self.commands.append(command)
                    if "-H" in command and self.return_304:
                        return completed(command, stdout="HTTP/2.0 304 Not Modified\n\n", returncode=1)
                    return tests_cls._rest_response_for_pr(command, self.rest_pr)
                if command[:3] == ["gh", "pr", "list"]:
                    self.commands.append(command)
                    return completed(command, stdout=json.dumps([self.gql_pr]))
                return super().run(args, **kwargs)

        # 1. Race: GraphQL reads pending, REST already turned green -> DO NOT cache stale pending!
        cache_race = auto_integrator.PrObservationCache(now_fn=lambda: 1000.0)
        res_race = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            RaceRunner(pending_pr, green_on_rest),
            execute=False,
            gate=approved_gate(),
            observation_cache=cache_race,
        )
        self.assertEqual(res_race.action, "waiting")
        self.assertIsNone(cache_race.get_waiting_entry(candidate))

        # 2. Same-SHA pending -> red transitions on non-304, evicts cache, blocks as ci-red.
        clock = [2000.0]
        cache_red = auto_integrator.PrObservationCache(now_fn=lambda: clock[0])
        auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            RaceRunner(pending_pr, pending_pr),
            execute=False,
            gate=approved_gate(),
            observation_cache=cache_red,
        )
        self.assertIsNotNone(cache_red.get_waiting_entry(candidate))
        clock[0] += 300.0
        res_red = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            RaceRunner(red_pr, red_pr),
            execute=True,
            gate=approved_gate(),
            observation_cache=cache_red,
        )
        self.assertEqual(res_red.action, "blocked")
        self.assertIn("Smoke acceptance", res_red.detail)
        self.assertIsNone(cache_red.get_waiting_entry(candidate))

        # 3. Revocation / generation change bypasses cache even if REST would return 304.
        cache_rev = auto_integrator.PrObservationCache(now_fn=lambda: 3000.0)
        auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            RaceRunner(pending_pr, pending_pr),
            execute=False,
            gate=approved_gate(),
            observation_cache=cache_rev,
        )
        bumped = self._candidate(generation=2)
        revoked_runner = RaceRunner(pending_pr, pending_pr, return_304=True)
        auto_integrator.integrate_candidate(
            bumped,
            auto_integrator.Settings(),
            revoked_runner,
            execute=False,
            gate=approved_gate(),
            observation_cache=cache_rev,
        )
        self.assertEqual(sum(1 for c in revoked_runner.commands if c[:3] == ["gh", "pr", "list"]), 1)

    def test_canonical_gate_304_does_not_extend_30m_snapshot_ttl(self) -> None:
        """Finding 2: simulating 300s runs up to 4200s must refetch after 1800s TTL."""
        candidate = self._candidate()
        pr = green_pr(number=44)
        pr["url"] = "https://github.com/ajoe734/pantheon/pull/44"
        pr["state"] = "OPEN"
        pr["statusCheckRollup"] = [
            {
                "__typename": "CheckRun",
                "name": "Smoke acceptance",
                "workflowName": "Branch CI Gate",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
            },
            {
                "__typename": "StatusContext",
                "context": "Pantheon canonical review gate",
                "state": "PENDING",
            },
        ]
        approve_ref = (
            "refs/tags/"
            + auto_integrator.github_review_bridge.review_proof_tag_name(
                decision=auto_integrator.github_review_bridge.APPROVE,
                head_sha=APPROVED_HEAD,
            )
        )
        tests_cls = self

        class Gate304Runner(FakeRunner):
            def run(self, args: Sequence[str], **kwargs: Any):  # type: ignore[override]
                command = [str(arg) for arg in args]
                if command[:3] == ["gh", "api", "-i"]:
                    self.commands.append(command)
                    if "-H" in command:
                        return completed(command, stdout="HTTP/2.0 304 Not Modified\n\n", returncode=1)
                    return tests_cls._rest_response_for_pr(command, pr)
                if command[:3] == ["gh", "pr", "list"]:
                    self.commands.append(command)
                    return completed(command, stdout=json.dumps([pr]))
                return super().run(args, **kwargs)

        clock = [10000.0]
        cache = auto_integrator.PrObservationCache(now_fn=lambda: clock[0])
        total_pr_lists = 0
        initial_cached_at = None
        for step_sec in range(0, 4201, 300):
            clock[0] = 10000.0 + step_sec
            runner = Gate304Runner(pr=pr)
            runner.tag_refs.add(approve_ref)
            runner.tag_objects["1" * 40] = {
                "sha": "1" * 40,
                "tag": approve_ref.removeprefix("refs/tags/"),
                "message": "approve",
                "object": {"sha": APPROVED_HEAD, "type": "commit"},
            }
            runner.tag_payloads[approve_ref] = {
                "ref": approve_ref,
                "object": {"sha": "1" * 40, "type": "tag"},
            }
            res = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(),
                runner,
                execute=False,
                gate=approved_gate(),
                observation_cache=cache,
            )
            self.assertEqual(res.action, "waiting")
            total_pr_lists += sum(1 for c in runner.commands if c[:3] == ["gh", "pr", "list"])
            if step_sec == 0:
                entry = cache.get_entry(candidate)
                assert entry is not None
                initial_cached_at = entry["cached_at"]
            elif step_sec <= 1800:
                entry = cache.get_entry(candidate)
                assert entry is not None
                self.assertEqual(entry["cached_at"], initial_cached_at)
        # Expect at least 3 fresh pr lists across 0..4200s with 1800s TTL (0s, 2100s, 4200s).
        self.assertGreaterEqual(total_pr_lists, 3)

    def test_counterexample_1265_same_sha_mixed_pass_and_fail_both_orders_and_reruns(self) -> None:
        """Finding 3: different events never mask each other regardless of order; same-event reruns collapse."""
        head = "e293ce931b2d" + "0" * 28
        candidate = auto_integrator.TaskCandidate(
            task_id="FE-MGMT-ZERO-TOKEN-TIER1-GATE-20261226-DEV",
            title="Mixed PR/push run counterexample",
            owner="Codex",
            reviewer="Claude",
            branch="task/FE-MGMT-ZERO-TOKEN-TIER1-GATE-20261226-DEV",
            repository_id="execute_plans",
            repository_slug="ajoe734/execute-plans",
            target_branch="dev",
            raw_task={
                "status": "review_approved",
                "generation": 1,
                "delivery_binding": {"pr": 1265, "head_sha": head, "base": "dev"},
            },
        )
        gate = auto_integrator.ReviewGate(
            state={
                "tasks": [
                    {
                        "id": candidate.task_id,
                        "title": candidate.title,
                        "status": "review_approved",
                        "owner": "Codex",
                        "reviewer": "Claude",
                    }
                ]
            },
            events=[
                {
                    "ts": "2026-12-26T22:10:00Z",
                    "agent": "Claude",
                    "type": "review_approved",
                    "task_id": candidate.task_id,
                    "message": "Approved",
                    "review_binding": {
                        "pr": 1265,
                        "head_sha": head,
                        "head_branch": candidate.branch,
                        "base": "dev",
                    },
                }
            ],
        )

        # Case A (original timestamps) & Case B (swapped: push FAILURE earlier, PR SUCCESS later)
        # Tested both WITH explicit event field and WITHOUT event field (distinct run IDs).
        for label, pr_ts, push_ts, include_event in (
            ("orig_with_event", "2026-12-26T21:46:18Z", "2026-12-26T21:46:23Z", True),
            ("swapped_with_event", "2026-12-26T21:46:23Z", "2026-12-26T21:46:18Z", True),
            ("orig_no_event", "2026-12-26T21:46:18Z", "2026-12-26T21:46:23Z", False),
            ("swapped_no_event", "2026-12-26T21:46:23Z", "2026-12-26T21:46:18Z", False),
        ):
            with self.subTest(case=label):
                ok_item: dict[str, Any] = {
                    "__typename": "CheckRun",
                    "name": "Component merge gate",
                    "workflowName": "Frontend CI",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                    "startedAt": pr_ts,
                    "detailsUrl": "https://github.com/ajoe734/execute-plans/actions/runs/52010522593/job/1",
                }
                fail_item: dict[str, Any] = {
                    "__typename": "CheckRun",
                    "name": "Component merge gate",
                    "workflowName": "Frontend CI",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                    "startedAt": push_ts,
                    "detailsUrl": "https://github.com/ajoe734/execute-plans/actions/runs/52010520665/job/2",
                }
                if include_event:
                    ok_item["event"] = "pull_request"
                    fail_item["event"] = "push"
                pr = green_pr(number=1265, task_id=candidate.task_id)
                pr["url"] = "https://github.com/ajoe734/execute-plans/pull/1265"
                pr["headRefOid"] = head
                pr["commits"] = [{"oid": head, "committedDate": "2026-12-26T21:40:00Z"}]
                pr["statusCheckRollup"] = [
                    ok_item,
                    fail_item,
                    {
                        "__typename": "StatusContext",
                        "context": "Pantheon canonical review gate",
                        "state": "SUCCESS",
                    },
                ]
                cache = auto_integrator.PrObservationCache()
                runner = FakeRunner(pr=pr, origin_remote_slug="ajoe734/execute-plans")
                result = auto_integrator.integrate_candidate(
                    candidate,
                    auto_integrator.Settings(),
                    runner,
                    execute=True,
                    gate=gate,
                    observation_cache=cache,
                )
                self.assertEqual(result.action, "blocked")
                self.assertIn("Component merge gate", result.detail)
                self.assertIsNone(cache.get_waiting_entry(candidate))
                self.assertFalse(
                    any(c[:4] == ["gh", "api", "--method", "PUT"] for c in runner.commands)
                )

        # Case C: same-event rerun (both pull_request, enriched via GraphQL) collapses to green.
        rerun_pr = green_pr(number=1265, task_id=candidate.task_id)
        rerun_pr["url"] = "https://github.com/ajoe734/execute-plans/pull/1265"
        rerun_pr["headRefOid"] = head
        rerun_pr["statusCheckRollup"] = [
            {
                "__typename": "CheckRun",
                "name": "Component merge gate",
                "workflowName": "Frontend CI",
                "status": "COMPLETED",
                "conclusion": "FAILURE",
                "startedAt": "2026-12-26T21:46:18Z",
                "detailsUrl": "https://github.com/ajoe734/execute-plans/actions/runs/100/job/1",
            },
            {
                "__typename": "CheckRun",
                "name": "Component merge gate",
                "workflowName": "Frontend CI",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "startedAt": "2026-12-26T21:46:23Z",
                "detailsUrl": "https://github.com/ajoe734/execute-plans/actions/runs/200/job/2",
            },
        ]
        gql_runner = FakeRunner(
            pr=rerun_pr,
            requiredness_nodes=[
                {
                    "__typename": "CheckRun",
                    "name": "Component merge gate",
                    "detailsUrl": "https://github.com/ajoe734/execute-plans/actions/runs/100/job/1",
                    "isRequired": True,
                    "checkSuite": {"workflowRun": {"event": "pull_request", "databaseId": 100}},
                },
                {
                    "__typename": "CheckRun",
                    "name": "Component merge gate",
                    "detailsUrl": "https://github.com/ajoe734/execute-plans/actions/runs/200/job/2",
                    "isRequired": True,
                    "checkSuite": {"workflowRun": {"event": "pull_request", "databaseId": 200}},
                },
            ],
        )
        enriched = auto_integrator.enrich_pr_status_rollup(
            rerun_pr, gql_runner, require_diagnostic_candidate=True
        )
        assert enriched is not None
        self.assertEqual(
            auto_integrator.summarize_status_rollup(enriched["statusCheckRollup"]).state,
            "green",
        )

        # Case D: same workflow run ID rerun (no event) collapses to green.
        same_run_rollup = [
            {
                "__typename": "CheckRun",
                "name": "Component merge gate",
                "workflowName": "Frontend CI",
                "status": "COMPLETED",
                "conclusion": "FAILURE",
                "startedAt": "2026-12-26T21:46:18Z",
                "detailsUrl": "https://github.com/ajoe734/execute-plans/actions/runs/300/job/1",
            },
            {
                "__typename": "CheckRun",
                "name": "Component merge gate",
                "workflowName": "Frontend CI",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "startedAt": "2026-12-26T21:46:23Z",
                "detailsUrl": "https://github.com/ajoe734/execute-plans/actions/runs/300/job/2",
            },
        ]
        self.assertEqual(auto_integrator.summarize_status_rollup(same_run_rollup).state, "green")

    def test_valid_approve_proof_tag_skips_operator_tag_but_checks_reopen_and_caches_workflow_id(self) -> None:
        candidate = self._candidate()
        pr = green_pr(number=44)
        pr["url"] = "https://github.com/ajoe734/pantheon/pull/44"
        pr["state"] = "OPEN"
        pr["statusCheckRollup"] = [
            {
                "__typename": "CheckRun",
                "name": "Smoke acceptance",
                "workflowName": "Branch CI Gate",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
            },
            {
                "__typename": "StatusContext",
                "context": "Pantheon canonical review gate",
                "state": "PENDING",
            },
        ]
        approve_ref = (
            "refs/tags/"
            + auto_integrator.github_review_bridge.review_proof_tag_name(
                decision=auto_integrator.github_review_bridge.APPROVE,
                head_sha=APPROVED_HEAD,
            )
        )
        tests_cls = self

        class GateRunner(FakeRunner):
            def run(self, args: Sequence[str], **kwargs: Any):  # type: ignore[override]
                command = [str(arg) for arg in args]
                if command[:3] == ["gh", "api", "-i"]:
                    self.commands.append(command)
                    if "-H" in command:
                        return completed(command, stdout="HTTP/2.0 304 Not Modified\n\n", returncode=1)
                    return tests_cls._rest_response_for_pr(command, pr)
                if command[:3] == ["gh", "pr", "list"]:
                    self.commands.append(command)
                    return completed(command, stdout=json.dumps([pr]))
                return super().run(args, **kwargs)

        clock = [2000.0]
        cache = auto_integrator.PrObservationCache(now_fn=lambda: clock[0])
        runner = GateRunner(pr=pr)
        runner.tag_refs.add(approve_ref)
        runner.tag_objects["1" * 40] = {
            "sha": "1" * 40,
            "tag": approve_ref.removeprefix("refs/tags/"),
            "message": "approve",
            "object": {"sha": APPROVED_HEAD, "type": "commit"},
        }
        runner.tag_payloads[approve_ref] = {
            "ref": approve_ref,
            "object": {"sha": "1" * 40, "type": "tag"},
        }
        res = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=False,
            gate=approved_gate(),
            observation_cache=cache,
        )
        self.assertEqual(res.action, "waiting")
        joined_cmds = "\n".join(" ".join(c) for c in runner.commands)
        self.assertIn("approve", joined_cmds)
        self.assertIn("reopen", joined_cmds)
        self.assertNotIn("operator-accept", joined_cmds)
        self.assertEqual(cache.get_workflow_id("ajoe734/pantheon"), "123")

        # Second pass within GATE_REDISPATCH_MIN_INTERVAL_SECONDS with 3x HTTP 304
        # skips proof tags AND workflows list AND workflow runs!
        clock[0] += 120.0
        runner2 = GateRunner(pr=pr)
        res2 = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner2,
            execute=False,
            gate=approved_gate(),
            observation_cache=cache,
        )
        self.assertEqual(res2.action, "waiting")
        self.assertFalse(any("git/refs/tags/" in " ".join(c) for c in runner2.commands))
        self.assertFalse(any("actions/workflows" in " ".join(c) for c in runner2.commands))

    def test_cache_bounds_idle_cleanup_workflow_cap_and_bad_cached_at(self) -> None:
        """Finding 5: idle save() cleans expired items; 2200 workflow_ids capped <= 128 KiB; bad cached_at fails open."""
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "cache.json"
            cache_path.write_text("{corrupt json", encoding="utf-8")
            clock = [5000.0]
            cache = auto_integrator.PrObservationCache(cache_path, now_fn=lambda: clock[0])
            self.assertEqual(cache.entries, {})

            # Insert > PR_CACHE_MAX_ENTRIES and verify cap + save.
            for idx in range(auto_integrator.PR_CACHE_MAX_ENTRIES + 12):
                cand = self._candidate(task_id=f"T-{idx:03d}")
                pr = green_pr(number=idx + 1, task_id=f"T-{idx:03d}")
                clock[0] += 1.0
                cache.record_waiting_entry(
                    cand,
                    pr,
                    etags={"pulls_list_etag": '"a"', "check_runs_etag": '"b"', "commit_status_etag": '"c"'},
                    waiting_kind="checks_pending",
                )
            cache.save()
            saved = json.loads(cache_path.read_text(encoding="utf-8"))
            self.assertLessEqual(len(saved["entries"]), auto_integrator.PR_CACHE_MAX_ENTRIES)
            self.assertLessEqual(cache_path.stat().st_size, auto_integrator.PR_CACHE_MAX_BYTES)

            # Idle cleanup after 21601s with NO mutation (_dirty == False) MUST prune disk!
            clock[0] += auto_integrator.PR_CACHE_ENTRY_RETENTION_SECONDS + 1.0
            idle_cache = auto_integrator.PrObservationCache(cache_path, now_fn=lambda: clock[0])
            idle_cache.set_workflow_id("ajoe734/old-repo", "999")
            # Save once so workflow_id is persisted, then expire it too.
            idle_cache.save()
            clock[0] += auto_integrator.PR_CACHE_WORKFLOW_ID_TTL_SECONDS + 1.0
            idle_cache2 = auto_integrator.PrObservationCache(cache_path, now_fn=lambda: clock[0])
            self.assertFalse(idle_cache2._dirty)
            idle_cache2.save()
            after_idle = json.loads(cache_path.read_text(encoding="utf-8"))
            self.assertEqual(after_idle["entries"], {})
            self.assertEqual(after_idle["workflow_ids"], {})

            # Stress test: 2200 workflow_ids MUST stay <= PR_CACHE_MAX_WORKFLOW_IDS and <= 131072 B.
            stress_cache = auto_integrator.PrObservationCache(cache_path, now_fn=lambda: clock[0])
            for idx in range(2200):
                clock[0] += 0.01
                stress_cache.set_workflow_id(f"org/repo-{idx:04d}", str(100000 + idx))
            stress_cache.save()
            saved_stress = json.loads(cache_path.read_text(encoding="utf-8"))
            self.assertLessEqual(
                len(saved_stress["workflow_ids"]), auto_integrator.PR_CACHE_MAX_WORKFLOW_IDS
            )
            self.assertLessEqual(cache_path.stat().st_size, auto_integrator.PR_CACHE_MAX_BYTES)

            # Valid JSON with bad cached_at MUST NOT raise ValueError/TypeError and MUST fail open.
            bad_payload = {
                "schema": auto_integrator.PR_CACHE_SCHEMA,
                "entries": {
                    "ajoe734/pantheon::BAD-1": {
                        "cached_at": "not-a-number",
                        "pr": green_pr(number=1),
                        "etags": {"pulls_list_etag": '"a"'},
                    },
                    "ajoe734/pantheon::BAD-2": {
                        "cached_at": True,
                        "pr": green_pr(number=2),
                        "etags": {"pulls_list_etag": '"a"'},
                    },
                    "ajoe734/pantheon::BAD-3": {
                        "cached_at": None,
                        "pr": green_pr(number=3),
                        "etags": {"pulls_list_etag": '"a"'},
                    },
                },
                "workflow_ids": {
                    "ajoe734/pantheon": {"workflow_id": "123", "cached_at": "oops"},
                },
            }
            cache_path.write_text(json.dumps(bad_payload), encoding="utf-8")
            bad_cache = auto_integrator.PrObservationCache(cache_path, now_fn=lambda: clock[0])
            self.assertEqual(bad_cache.entries, {})
            self.assertEqual(bad_cache.workflow_ids, {})
            self.assertIsNone(bad_cache.get_waiting_entry(self._candidate(task_id="BAD-1")))
            self.assertIsNone(bad_cache.get_workflow_id("ajoe734/pantheon"))
            bad_cache.save()
            cleaned = json.loads(cache_path.read_text(encoding="utf-8"))
            self.assertEqual(cleaned["entries"], {})
            self.assertEqual(cleaned["workflow_ids"], {})

            # Invalidate target branch drops all matching dev entries.
            cand = self._candidate(task_id="TTL-001", generation=1)
            bad_cache.record_waiting_entry(
                cand,
                green_pr(number=9, task_id="TTL-001"),
                etags={"pulls_list_etag": '"a"', "check_runs_etag": '"b"', "commit_status_etag": '"c"'},
                waiting_kind="checks_pending",
            )
            self.assertIsNotNone(bad_cache.get_waiting_entry(cand))
            self.assertIsNone(bad_cache.get_waiting_entry(self._candidate(task_id="TTL-001", generation=2)))
            bad_cache.invalidate_target_branch("ajoe734/pantheon", "dev")
            self.assertEqual(bad_cache.entries, {})

    def test_default_pr_cache_file_lives_under_gitignored_worker_runtime(self) -> None:
        self.assertEqual(
            auto_integrator.DEFAULT_PR_CACHE_FILE,
            ".orchestrator/worker-runtime/auto-integrator-pr-cache.json",
        )
        self.assertEqual(
            Path(auto_integrator.DEFAULT_PR_CACHE_FILE).parts[:2],
            (".orchestrator", "worker-runtime"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / auto_integrator.DEFAULT_PR_CACHE_FILE
            self.assertFalse(cache_path.parent.exists())
            cache = auto_integrator.PrObservationCache(cache_path, now_fn=lambda: 5000.0)
            cache.set_workflow_id("ajoe734/pantheon", "12345")
            cache.save()
            self.assertTrue(cache_path.parent.is_dir())
            self.assertTrue(cache_path.is_file())
            self.assertEqual(cache_path.stat().st_mode & 0o777, 0o600)
            saved = json.loads(cache_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["schema"], auto_integrator.PR_CACHE_SCHEMA)
            self.assertEqual(saved["workflow_ids"]["ajoe734/pantheon"]["workflow_id"], "12345")

    def test_101_check_contexts_always_use_number_list_and_pr_view(self) -> None:
        """gh v2.45.0 pr list truncates statusCheckRollup at 100 contexts and costs 10 pts vs 2 pts for list(number)+view."""
        candidate = self._candidate()
        base_pr = green_pr(number=44)
        base_pr["url"] = "https://github.com/ajoe734/pantheon/pull/44"
        base_pr["state"] = "OPEN"

        rollup_101 = [
            *[{**item, "isRequired": True} for item in base_pr["statusCheckRollup"]],
            *[
                {
                    "__typename": "CheckRun",
                    "name": f"Check {idx:03d}",
                    "workflowName": "Branch CI Gate",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                    "isRequired": False,
                }
                for idx in range(1, 96)
            ],
            {
                "__typename": "CheckRun",
                "name": "Check 101",
                "workflowName": "Branch CI Gate",
                "status": "COMPLETED",
                "conclusion": "FAILURE",
                "isRequired": True,
            },
        ]
        self.assertEqual(len(rollup_101), 101)
        full_101_pr = {**base_pr, "statusCheckRollup": rollup_101}
        truncated_100_pr = {**base_pr, "statusCheckRollup": rollup_101[:100]}
        small_99_pr = {**base_pr, "statusCheckRollup": rollup_101[:99]}

        class TruncatingListRunner(FakeRunner):
            def __init__(self, list_pr: Mapping[str, Any], view_pr: Mapping[str, Any]) -> None:
                super().__init__(pr=view_pr)
                self.list_pr = list_pr
                self.view_pr = view_pr

            def run(self, args: Sequence[str], **kwargs: Any):  # type: ignore[override]
                command = [str(arg) for arg in args]
                if command[:3] == ["gh", "pr", "list"]:
                    self.commands.append(command)
                    fields = command[command.index("--json") + 1]
                    if fields == "number":
                        return completed(command, stdout=json.dumps([{"number": self.list_pr["number"]}]))
                    return completed(command, stdout=json.dumps([self.list_pr]))
                if command[:3] == ["gh", "pr", "view"]:
                    self.commands.append(command)
                    return completed(command, stdout=json.dumps(self.view_pr))
                return super().run(args, **kwargs)

        # 1. bypass_cache=True always calls gh pr list --json number + gh pr view and sees #101.
        r_bypass = TruncatingListRunner(truncated_100_pr, full_101_pr)
        fetched_bypass = auto_integrator.fetch_pr_for_task(
            candidate, auto_integrator.Settings(), r_bypass, bypass_cache=True
        )
        assert fetched_bypass is not None
        self.assertEqual(len(fetched_bypass["statusCheckRollup"]), 101)
        self.assertEqual(fetched_bypass["statusCheckRollup"][-1]["conclusion"], "FAILURE")
        list_cmd = next(c for c in r_bypass.commands if c[:3] == ["gh", "pr", "list"])
        self.assertEqual(list_cmd[list_cmd.index("--json") + 1], "number")
        self.assertEqual(sum(1 for c in r_bypass.commands if c[:3] == ["gh", "pr", "view"]), 1)

        # 2. bypass_cache=False with 101 contexts also calls gh pr list --json number + gh pr view and sees #101.
        r_boundary = TruncatingListRunner(truncated_100_pr, full_101_pr)
        fetched_boundary = auto_integrator.fetch_pr_for_task(
            candidate, auto_integrator.Settings(), r_boundary, bypass_cache=False
        )
        assert fetched_boundary is not None
        self.assertEqual(len(fetched_boundary["statusCheckRollup"]), 101)
        self.assertEqual(fetched_boundary["statusCheckRollup"][-1]["conclusion"], "FAILURE")
        boundary_list_cmd = next(c for c in r_boundary.commands if c[:3] == ["gh", "pr", "list"])
        self.assertEqual(boundary_list_cmd[boundary_list_cmd.index("--json") + 1], "number")
        self.assertEqual(sum(1 for c in r_boundary.commands if c[:3] == ["gh", "pr", "view"]), 1)

        # 3. bypass_cache=False with 99-item rollup ALSO uses gh pr list --json number + gh pr view (2 pts vs 10 pts).
        r_small = TruncatingListRunner(small_99_pr, small_99_pr)
        fetched_small = auto_integrator.fetch_pr_for_task(
            candidate, auto_integrator.Settings(), r_small, bypass_cache=False
        )
        assert fetched_small is not None
        self.assertEqual(len(fetched_small["statusCheckRollup"]), 99)
        small_list_cmd = next(c for c in r_small.commands if c[:3] == ["gh", "pr", "list"])
        self.assertEqual(small_list_cmd[small_list_cmd.index("--json") + 1], "number")
        self.assertEqual(sum(1 for c in r_small.commands if c[:3] == ["gh", "pr", "view"]), 1)

        # 4. End-to-end integrate_candidate with 101 contexts blocks merge (0 PUT).
        r_e2e = TruncatingListRunner(truncated_100_pr, full_101_pr)
        res_e2e = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(smoke_commands=("true",)),
            r_e2e,
            execute=True,
            gate=approved_gate(),
        )
        self.assertEqual(res_e2e.action, "blocked")
        self.assertIn("Check 101", res_e2e.detail)
        self.assertFalse(any(c[:4] == ["gh", "api", "--method", "PUT"] for c in r_e2e.commands))

        # 5. Initial pass sees small passing PR (via list(number)+view), then revalidate_before_merge
        #    encounters 101 contexts -> second pr view sees #101 FAILURE and aborts merge.
        small_passing_pr = {**base_pr, "statusCheckRollup": rollup_101[:5]}

        class RaceTo101Runner(TruncatingListRunner):
            def __init__(self) -> None:
                super().__init__(small_passing_pr, small_passing_pr)
                self.view_calls = 0

            def run(self, args: Sequence[str], **kwargs: Any):  # type: ignore[override]
                command = [str(arg) for arg in args]
                if command[:3] == ["gh", "pr", "view"]:
                    self.view_calls += 1
                    self.view_pr = small_passing_pr if self.view_calls == 1 else full_101_pr
                return super().run(args, **kwargs)

        r_race = RaceTo101Runner()
        res_race = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(smoke_commands=("true",)),
            r_race,
            execute=True,
            gate=approved_gate(),
        )
        self.assertEqual(res_race.action, "blocked")
        self.assertIn("Check 101", res_race.detail)
        race_list_cmds = [c for c in r_race.commands if c[:3] == ["gh", "pr", "list"]]
        for cmd in race_list_cmds:
            self.assertEqual(cmd[cmd.index("--json") + 1], "number")
        self.assertEqual(sum(1 for c in r_race.commands if c[:3] == ["gh", "pr", "view"]), 2)
        self.assertFalse(any(c[:4] == ["gh", "api", "--method", "PUT"] for c in r_race.commands))


class MakeIntegratorTagLookupTests(unittest.TestCase):
    def test_lookup_returns_none_on_404(self) -> None:
        class NotFoundRunner:
            def run_json(self, args: Sequence[str], **kwargs: Any) -> Any:
                raise auto_integrator.github_review_bridge.GitHubReviewBridgeError("Not Found (HTTP 404)")

        lookup = auto_integrator.make_integrator_tag_lookup(NotFoundRunner())
        result = lookup("ajoe734/pantheon", "refs/tags/pantheon-review/approve/xyz")
        self.assertIsNone(result)

    def test_lookup_returns_malformed_payload_on_none_response(self) -> None:
        class NoneRunner:
            def run_json(self, args: Sequence[str], **kwargs: Any) -> Any:
                return None

        lookup = auto_integrator.make_integrator_tag_lookup(NoneRunner())
        result = lookup("ajoe734/pantheon", "refs/tags/pantheon-review/approve/xyz")
        self.assertIsInstance(result, auto_integrator.canonical_review_gate_ci.MalformedPayload)
        self.assertIsNone(result.raw)

    def test_lookup_returns_empty_mapping_without_collapsing_to_none(self) -> None:
        class EmptyDictRunner:
            def run_json(self, args: Sequence[str], **kwargs: Any) -> Any:
                return {}

        lookup = auto_integrator.make_integrator_tag_lookup(EmptyDictRunner())
        result = lookup("ajoe734/pantheon", "refs/tags/pantheon-review/approve/xyz")
        self.assertEqual(result, {})

    def test_lookup_returns_empty_list_without_collapsing_to_none(self) -> None:
        class EmptyListRunner:
            def run_json(self, args: Sequence[str], **kwargs: Any) -> Any:
                return []

        lookup = auto_integrator.make_integrator_tag_lookup(EmptyListRunner())
        result = lookup("ajoe734/pantheon", "refs/tags/pantheon-review/approve/xyz")
        self.assertEqual(result, [])

    def test_lookup_raises_on_non_404_error(self) -> None:
        class ServerErrorRunner:
            def run_json(self, args: Sequence[str], **kwargs: Any) -> Any:
                raise auto_integrator.github_review_bridge.GitHubReviewBridgeError("HTTP 500 Internal Server Error")

        lookup = auto_integrator.make_integrator_tag_lookup(ServerErrorRunner())
        with self.assertRaisesRegex(auto_integrator.github_review_bridge.GitHubReviewBridgeError, "500 Internal Server Error"):
            lookup("ajoe734/pantheon", "refs/tags/pantheon-review/approve/xyz")

    def test_integrator_http_503_is_not_absence_even_when_head_contains_404(self) -> None:
        head = "404" + "a" * 37
        repo = "ajoe734/pantheon"
        ref = f"refs/tags/{auto_integrator.github_review_bridge.review_proof_tag_name(decision='reopen', head_sha=head)}"
        runner = auto_integrator.CommandRunner()
        client = auto_integrator.GitHubJsonCommandRunner(runner, root=Path.cwd())
        with mock.patch.object(auto_integrator.subprocess, "run", return_value=subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="gh: Service Unavailable (HTTP 503)")):
            result = auto_integrator.canonical_review_gate_ci.inspect_proof_tag(
                repository=repo,
                ref=ref,
                expected_head_sha=head,
                lookup=auto_integrator.make_integrator_tag_lookup(client),
            )
        self.assertEqual(result.status, "api_error")


class DispatchedFullCiFailureTests(unittest.TestCase):
    """A dispatched full CI failure never joins the PR rollup (PR #9399)."""

    REPO = "ajoe734/pantheon"
    BRANCH = "task/ABC-001"
    RUN_ID = 52053256628
    CONFIG = {
        "review_gate": {"github_review_bridge_required": True},
        "branch_workflow": {
            "task_pr": {
                "required_status_checks": [
                    "Commit trailers",
                    "Runtime mirror guard",
                    "Smoke acceptance",
                    "Service suites",
                    "Pantheon canonical review gate",
                ]
            }
        },
    }

    @staticmethod
    def _pr() -> dict[str, Any]:
        pr = green_pr(number=44)
        pr["mergeStateStatus"] = "BLOCKED"
        pr["statusCheckRollup"] = [
            {"name": name, "conclusion": "SUCCESS", "status": "COMPLETED"}
            for name in (
                "Publish canonical review status",
                "Commit trailers",
                "Runtime mirror guard",
                "PR fast checks",
            )
        ] + [{"context": "Pantheon canonical review gate", "state": "SUCCESS"}]
        return pr

    def _run(self, **changes: Any) -> dict[str, Any]:
        repo = {"full_name": self.REPO}
        return {
            "id": self.RUN_ID,
            "run_attempt": 1,
            "run_started_at": "2026-12-27T03:53:28Z",
            "event": "workflow_dispatch",
            "path": ".github/workflows/branch-ci.yml",
            "status": "completed",
            "conclusion": "failure",
            "head_sha": APPROVED_HEAD,
            "head_branch": self.BRANCH,
            "display_title": f"Branch CI Gate PR#44 {APPROVED_HEAD}",
            "repository": repo,
            "head_repository": repo,
            "pull_requests": [
                {
                    "number": 44,
                    "head": {"sha": APPROVED_HEAD, "ref": self.BRANCH},
                    "base": {"ref": "dev"},
                }
            ],
            **changes,
        }

    @classmethod
    def _jobs(cls, **conclusions: str) -> list[dict[str, Any]]:
        results = {
            "Pin dispatch merge base": "success",
            "Smoke acceptance": "success",
            "Test sweep (shard 1)": "failure",
            "Service suites": "failure",
            **conclusions,
        }
        steps = {
            "Pin dispatch merge base": "Validate PR and pin merge base",
            "Service suites": "Require every leg to succeed",
        }
        return [
            {
                "id": 160982179274 + index,
                "name": name,
                "status": "completed",
                "conclusion": conclusion,
                "head_sha": APPROVED_HEAD,
                "run_id": cls.RUN_ID,
                "run_attempt": 1,
                "steps": [
                    {
                        "name": steps.get(name, "Prepare merged PR tree"),
                        "status": "completed",
                        "conclusion": "success",
                    }
                ],
            }
            for index, (name, conclusion) in enumerate(results.items())
        ]

    def _runner(
        self,
        runs: Any = None,
        jobs: Any = None,
        *,
        pr: Mapping[str, Any] | None = None,
    ) -> FakeRunner:
        runs = [self._run()] if runs is None else runs
        jobs = self._jobs() if jobs is None else jobs
        runs_path = (
            f"repos/{self.REPO}/actions/workflows/branch-ci.yml/runs"
            f"?head_sha={APPROVED_HEAD}&per_page=100"
        )
        dispatched_runs_prefix = (
            f"repos/{self.REPO}/actions/workflows/456/runs",
            f"repos/{self.REPO}/actions/runs?",
        )
        jobs_path = f"repos/{self.REPO}/actions/runs/{self.RUN_ID}/attempts/"

        class Runner(FakeRunner):
            def run(self, args: Sequence[str], **kwargs: Any):  # type: ignore[override]
                command = [str(arg) for arg in args]
                endpoint = command[-1]
                if endpoint == runs_path or (
                    endpoint.startswith(dispatched_runs_prefix) and "POST" not in command
                ):
                    if isinstance(runs, dict):
                        body = runs
                    elif endpoint.startswith(dispatched_runs_prefix):
                        page_match = auto_integrator.re.search(r"[?&]page=(\d+)", endpoint)
                        page = int(page_match.group(1)) if page_match else 1
                        per_page = auto_integrator.github_review_bridge.FULL_CI_RUNS_PER_PAGE
                        start = (page - 1) * per_page
                        body = {
                            "total_count": len(runs),
                            "workflow_runs": list(runs[start : start + per_page]),
                        }
                    else:
                        body = {
                            "total_count": len(runs),
                            "workflow_runs": runs,
                        }
                elif endpoint.startswith(jobs_path):
                    body = jobs if isinstance(jobs, dict) else {
                        "total_count": len(jobs),
                        "jobs": jobs,
                    }
                else:
                    return super().run(args, **kwargs)
                self.commands.append(command)
                return completed(command, stdout=json.dumps(body))

        return Runner(pr=pr or self._pr())

    def _integrate(self, runner: FakeRunner, status_root: Path, **kwargs: Any):
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch=self.BRANCH,
            repository_slug=self.REPO,
            raw_task={
                "generation": 1,
                "delivery_binding": {"pr": 44, "head_sha": APPROVED_HEAD},
            },
        )
        return auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(
                status_identity_sha256="d" * 64,
                command_runtime_sha="b" * 40,
            ),
            runner,
            status_root=status_root,
            execute=True,
            gate=approved_gate(),
            config=self.CONFIG,
            **kwargs,
        )

    @staticmethod
    def _requests(status_root: Path) -> list[Path]:
        return list((status_root / auto_integrator.UNBLOCK_REQUEST_INBOX).glob("*.json"))

    @staticmethod
    def _actions_queries(runner: FakeRunner) -> list[str]:
        return [c[-1] for c in runner.commands if "/actions/" in c[-1]]

    def _assert_no_write(self, runner: FakeRunner) -> None:
        self.assertEqual(runner.dispatches, [])
        self.assertFalse(any("/merge" in arg for c in runner.commands for arg in c))
        self.assertFalse(any(c[:3] == ["gh", "pr", "merge"] for c in runner.commands))

    @staticmethod
    def _aged(minutes: int) -> str:
        from datetime import datetime, timedelta, timezone

        moment = datetime.now(timezone.utc) - timedelta(minutes=minutes)
        return moment.isoformat().replace("+00:00", "Z")

    def _failed_run(self, minutes: int, **changes: Any) -> dict[str, Any]:
        stamp = self._aged(minutes)
        return self._run(created_at=stamp, updated_at=stamp, **changes)

    def _publish_jobs(self, **conclusions: str) -> list[dict[str, Any]]:
        return self._jobs(
            **{
                "Test sweep (shard 1)": "success",
                "Service suites": "success",
                "Publish PR full CI status": "failure",
                **conclusions,
            }
        )

    def _pin_failed_jobs(self) -> list[dict[str, Any]]:
        jobs = self._jobs(
            **{
                "Pin dispatch merge base": "failure",
                "Smoke acceptance": "skipped",
                "Test sweep (shard 1)": "skipped",
            }
        )
        jobs[0]["steps"][0]["conclusion"] = "failure"
        return jobs

    def _recovery_runner(
        self,
        *,
        runs: Any,
        jobs: Any,
        pr: Mapping[str, Any] | None = None,
        blobs: Mapping[str, str] | None = None,
    ) -> FakeRunner:
        """Adds the compare/contents reads and the job rerun POST."""

        runner = self._runner(runs=runs, jobs=jobs, pr=pr)
        healthy = runner.run
        shas = {"base-tip": "w1", APPROVED_HEAD: "w1", "merge-base": "w1", **(blobs or {})}
        runner.reruns = []

        def run(args: Sequence[str], **kwargs: Any):
            command = [str(arg) for arg in args]
            endpoint = command[-1]
            if endpoint.endswith("/rerun"):
                runner.reruns.append(endpoint)
                body: Any = {}
            elif "/compare/" in endpoint:
                body = {
                    "base_commit": {"sha": "base-tip"},
                    "merge_base_commit": {"sha": "merge-base"},
                    "files": [{"filename": "scripts/x.py"}],
                }
            elif "/contents/" in endpoint:
                body = {"sha": shas[endpoint.rsplit("?ref=", 1)[1]]}
            else:
                return healthy(args, **kwargs)
            runner.commands.append(command)
            return completed(command, stdout=json.dumps(body))

        runner.run = run
        return runner

    def test_publication_failure_reruns_only_the_publish_job(self) -> None:
        partial = self._pr()
        partial["statusCheckRollup"].append(
            {"context": "Smoke acceptance", "state": "SUCCESS"}
        )
        for label, pr in (("all unreported", self._pr()), ("partial", partial)):
            jobs = self._publish_jobs()
            for age, expected_reruns in ((1, 0), (30, 1), (1440, 1)):
                with self.subTest(label, age=age), tempfile.TemporaryDirectory() as tmp:
                    runner = self._recovery_runner(
                        runs=[self._failed_run(age)], jobs=jobs, pr=pr
                    )
                    result = self._integrate(runner, Path(tmp))
                    self.assertEqual(result.action, "waiting", result.detail)
                    self.assertEqual(len(runner.reruns), expected_reruns)
                    if expected_reruns:
                        self.assertTrue(
                            runner.reruns[0].endswith(f"/jobs/{jobs[-1]['id']}/rerun")
                        )
                    self._assert_no_write(runner)
                    self.assertEqual(self._requests(Path(tmp)), [])

    def test_known_failed_run_must_be_confirmed_before_redispatch(self) -> None:
        jobs = self._pin_failed_jobs()
        first = self._failed_run(40)
        untitled = {"display_title": "Branch CI Gate"}
        newer = self._failed_run(1, run_attempt=2)
        recent = {"updated_at": self._aged(1)}
        for label, first_run, second_run, posts in (
            ("consistent", first, first, 1),
            ("newer_update_time", first, {**first, **recent}, 0),
            ("missing_then_newer_update_time", {**first, "updated_at": None}, {**first, **recent}, 0),
            ("untitled", first, {**first, **untitled}, 0),
            ("untitled_newer_attempt", first, {**newer, **untitled}, 0),
            (
                "untitled_later_attempt",
                {**first, "run_attempt": 2},
                {**self._failed_run(20, run_attempt=3), **untitled},
                0,
            ),
            ("titled_newer_attempt", first, newer, 0),
        ):
            with self.subTest(label), tempfile.TemporaryDirectory() as tmp:
                attempt_jobs = [
                    {**job, "run_attempt": first_run["run_attempt"]} for job in jobs
                ]
                runner = self._recovery_runner(runs=[first_run], jobs=attempt_jobs)
                healthy = runner.run

                def run(args: Sequence[str], **kwargs: Any):
                    command = [str(arg) for arg in args]
                    if "/actions/runs?" not in command[-1]:
                        return healthy(args, **kwargs)
                    runner.commands.append(command)
                    return completed(
                        command, stdout=json.dumps({"workflow_runs": [second_run]})
                    )

                runner.run = run
                result = self._integrate(runner, Path(tmp))
                self.assertEqual(len(runner.branch_ci_dispatches), posts, result.detail)
                self.assertNotEqual(result.action, "merged", result.detail)

    def test_publication_retry_budget_is_bounded(self) -> None:
        limit = auto_integrator.FULL_CI_PUBLISH_MAX_ATTEMPTS
        jobs = [{**job, "run_attempt": limit} for job in self._publish_jobs()]
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._recovery_runner(
                runs=[self._failed_run(30, run_attempt=limit)], jobs=jobs
            )
            result = self._integrate(runner, Path(tmp))
            self.assertEqual(result.action, "blocked", result.detail)
            self.assertIn("budget exhausted", result.detail)
            self.assertEqual(runner.reruns, [])
            self.assertEqual(self._requests(Path(tmp)), [])
            self._assert_no_write(runner)

    def test_publication_failure_without_proof_never_reruns_or_merges(self) -> None:
        pr = self._pr()
        pr["mergeStateStatus"] = "CLEAN"
        for label, jobs in (
            ("skipped smoke", self._publish_jobs(**{"Smoke acceptance": "skipped"})),
            ("cancelled suites", self._publish_jobs(**{"Service suites": "cancelled"})),
            ("truncated", {"total_count": 9, "jobs": self._publish_jobs()}),
        ):
            with self.subTest(label), tempfile.TemporaryDirectory() as tmp:
                runner = self._recovery_runner(
                    runs=[self._failed_run(1)], jobs=jobs, pr=pr
                )
                result = self._integrate(runner, Path(tmp))
                self.assertEqual(result.action, "waiting", result.detail)
                self.assertEqual(runner.reruns, [])
                self.assertEqual(self._requests(Path(tmp)), [])
                self._assert_no_write(runner)

    def test_publication_failure_with_proven_jobs_passes_the_merge_lock(self) -> None:
        pr = self._pr()
        pr["mergeStateStatus"] = "CLEAN"
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._recovery_runner(
                runs=[self._failed_run(1)], jobs=self._publish_jobs(), pr=pr
            )
            result = self._integrate(runner, Path(tmp))
            self.assertEqual(result.action, "merged", result.detail)
            self.assertEqual(self._requests(Path(tmp)), [])
            self.assertEqual(runner.reruns, [])
            self.assertEqual(runner.dispatches, [])

    def test_workflow_drift_returns_the_source_once(self) -> None:
        drift = {"base-tip": "w2"}
        with tempfile.TemporaryDirectory() as tmp:
            results = []
            for age in (1, 30, 1440):
                runner = self._recovery_runner(
                    runs=[self._failed_run(age)],
                    jobs=self._pin_failed_jobs(),
                    blobs=drift,
                )
                results.append(self._integrate(runner, Path(tmp)))
                self.assertEqual(runner.branch_ci_dispatches, [])
                self._assert_no_write(runner)
            self.assertEqual({r.action for r in results}, {"blocked"})
            self.assertEqual(len(self._requests(Path(tmp))), 1)
            self.assertIn("branch-ci.yml drifted", results[0].detail)

    def test_transient_pin_failure_redispatches_after_cooldown_within_budget(
        self,
    ) -> None:
        for age, attempt, action, dispatches in (
            (1, 1, "waiting", 0),
            (30, 1, "waiting", 1),
            (1440, 2, "waiting", 1),
            (30, auto_integrator.FULL_CI_UNPROVEN_MAX_ATTEMPTS, "blocked", 0),
        ):
            jobs = [{**j, "run_attempt": attempt} for j in self._pin_failed_jobs()]
            with self.subTest(age=age, attempt=attempt), tempfile.TemporaryDirectory() as tmp:
                runner = self._recovery_runner(
                    runs=[self._failed_run(age, run_attempt=attempt)], jobs=jobs
                )
                result = self._integrate(runner, Path(tmp))
                self.assertEqual(result.action, action, result.detail)
                self.assertEqual(len(runner.branch_ci_dispatches), dispatches)
                self.assertEqual(self._requests(Path(tmp)), [])

    def test_proven_failure_returns_the_source_once_across_replays(self) -> None:
        from datetime import datetime, timedelta, timezone

        old_ts = (
            (datetime.now(timezone.utc) - timedelta(minutes=30))
            .isoformat()
            .replace("+00:00", "Z")
        )
        for label, run_overrides in (
            ("without_timestamps", {}),
            ("older_than_10m_cooldown", {"created_at": old_ts, "updated_at": old_ts}),
        ):
            with self.subTest(label), tempfile.TemporaryDirectory() as tmp:
                results = []
                for _ in range(3):
                    runner = self._runner(runs=[self._run(**run_overrides)])
                    results.append(self._integrate(runner, Path(tmp)))
                    self._assert_no_write(runner)
                    self.assertEqual(runner.branch_ci_dispatches, [])
                    self.assertEqual(len(self._actions_queries(runner)), 3)
                requests = self._requests(Path(tmp))
                self.assertEqual(len(requests), 1)
                request = json.loads(requests[0].read_text(encoding="utf-8"))
                self.assertEqual({r.action for r in results}, {"blocked"})
                self.assertEqual(len({r.unblock_task_id for r in results}), 1)
                self.assertEqual(request["reason"], "ci-red")
                self.assertEqual(request["head_sha"], APPROVED_HEAD)
                self.assertIn(f"{self.RUN_ID}/1 failed required Service suites", request["detail"])
                self.assertIn("Test sweep (shard 1)", request["detail"])

    def test_unproven_evidence_keeps_waiting(self) -> None:
        other = "f" * 40
        newer = {"id": self.RUN_ID + 1, "run_started_at": "2026-12-27T05:00:00Z"}
        foreign = {"full_name": "someone/pantheon"}
        bound = self._run()["pull_requests"][0]

        def one(**changes: Any) -> dict[str, Any]:
            return {"runs": [self._run(**changes)]}

        def after(**changes: Any) -> dict[str, Any]:
            return {"runs": [self._run(), self._run(**newer, **changes)]}

        def job(name: str, **changes: Any) -> dict[str, Any]:
            return {
                "jobs": [
                    {**j, **changes} if j["name"] == name else j for j in self._jobs()
                ]
            }

        def step(name: str, conclusion: str, **changes: Any) -> dict[str, Any]:
            steps = next(j for j in self._jobs() if j["name"] == name)["steps"]
            return job(name, steps=[{**steps[0], "conclusion": conclusion, **changes}])

        def unknown_leg(name: str) -> dict[str, Any]:
            jobs = self._jobs(**{"Test sweep (shard 1)": "skipped", name: "failure"})
            return {"jobs": jobs}

        cases = {
            "missing run": {"runs": []},
            "other head": one(head_sha=other),
            "other PR title": one(display_title=f"Branch CI Gate PR#45 {APPROVED_HEAD}"),
            "other head title": one(display_title=f"Branch CI Gate PR#44 {other}"),
            "other PR binding": one(pull_requests=[{**bound, "number": 45}]),
            "no PR binding": one(pull_requests=[]),
            "contradicting PR branch": one(
                pull_requests=[
                    {**bound, "head": {**bound["head"], "ref": "task/OTHER"}}
                ]
            ),
            "other PR base": one(pull_requests=[{**bound, "base": {"ref": "master"}}]),
            "jobs of an earlier attempt": one(run_attempt=2),
            "job of other run": job("Service suites", run_id=self.RUN_ID + 1),
            "job still running": job(
                "Smoke acceptance", status="in_progress", conclusion=None
            ),
            "duplicate required job": {
                "jobs": self._jobs()
                + [{**self._jobs()[-1], "id": 1, "conclusion": "success"}]
            },
            "pin step skipped": step("Pin dispatch merge base", "skipped"),
            "pin step running": step(
                "Pin dispatch merge base", "success", status="in_progress"
            ),
            "leg tree step running": step(
                "Test sweep (shard 1)", "success", status="in_progress"
            ),
            "leg and aggregate share a job id": job(
                "Service suites", id=self._jobs()[2]["id"]
            ),
            "unknown leg with a known prefix": unknown_leg(
                "Research suite experimental"
            ),
            "shard outside the matrix": unknown_leg("Test sweep (shard 99)"),
            "leg tree not prepared": step("Test sweep (shard 1)", "failure"),
            "leg without steps": job("Test sweep (shard 1)", steps=[]),
            "aggregate without failed leg": {
                "jobs": self._jobs(**{"Test sweep (shard 1)": "success"})
            },
            "two PR bindings": one(pull_requests=[bound, {**bound, "number": 45}]),
            "other repository": one(repository=foreign),
            "fork head": one(head_repository=foreign),
            "other branch": one(head_branch="task/OTHER"),
            "other workflow": one(path=".github/workflows/other.yml"),
            "not a dispatch": one(event="pull_request"),
            "running": one(status="in_progress", conclusion=None),
            "rerun attempt running": one(run_attempt=2, status="queued", conclusion=None),
            "rerun attempt passed": one(run_attempt=2, conclusion="success"),
            "cancelled": one(conclusion="cancelled"),
            "stale failure, newer success": after(conclusion="success"),
            "newer run running": after(status="in_progress", conclusion=None),
            "tied start": {"runs": [self._run(), self._run(id=self.RUN_ID + 1)]},
            "runs truncated": {"runs": {"total_count": 2, "workflow_runs": [self._run()]}},
            "runs malformed": {"runs": {"total_count": 1}},
            "jobs truncated": {"jobs": {"total_count": 9, "jobs": self._jobs()}},
            "jobs malformed": {"jobs": {"total_count": 0}},
            "merge tree unproven": {"jobs": self._jobs(**{"Pin dispatch merge base": "failure"})},
            "only optional job failed": {"jobs": self._jobs(**{"Service suites": "success"})},
            "required job cancelled": {"jobs": self._jobs(**{"Service suites": "cancelled"})},
            "job of other head": {"jobs": [{**j, "head_sha": other} for j in self._jobs()]},
            "all success": {
                "runs": [self._run(conclusion="success")],
                "jobs": self._jobs(**{"Service suites": "success", "Test sweep (shard 1)": "success"}),
            },
        }
        dispatchable_labels = {
            "missing run",
            "other head",
            "other PR title",
            "other head title",
            "other branch",
            "not a dispatch",
        }
        for label, kwargs in cases.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as tmp:
                runner = self._runner(**kwargs)
                result = self._integrate(runner, Path(tmp))
                self.assertEqual(result.action, "waiting", result.detail)
                self.assertIn("checks are pending", result.detail)
                self.assertIsNone(result.unblock_task_id)
                self.assertEqual(self._requests(Path(tmp)), [])
                self._assert_no_write(runner)
                if label in dispatchable_labels:
                    self.assertEqual(len(runner.branch_ci_dispatches), 1, label)
                else:
                    self.assertEqual(runner.branch_ci_dispatches, [], label)

    def test_each_required_job_is_judged_on_its_own_evidence(self) -> None:
        skipped = {
            "Smoke acceptance": "skipped",
            "Test sweep (shard 1)": "skipped",
        }
        unprepared_shard = self._jobs(**{"Smoke acceptance": "failure"})
        unprepared_shard[2]["steps"][0]["conclusion"] = "failure"
        second_shard = self._jobs(**{"Test sweep (shard 2)": "failure"})
        second_shard[-1]["steps"][0]["conclusion"] = "failure"
        cases = {
            name: (name, self._jobs(**skipped, **{name: "failure"}))
            for name in ("Runtime mirror guard", "Commit trailers")
        }
        cases["smoke beside unprepared shard"] = ("Smoke acceptance", unprepared_shard)
        cases["one proven shard of two"] = ("Service suites", second_shard)
        for label, (failed, jobs) in cases.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as tmp:
                for _ in range(2):
                    runner = self._runner(jobs=jobs)
                    result = self._integrate(runner, Path(tmp))
                    self.assertEqual(result.action, "blocked", result.detail)
                    self.assertIn(f"failed required {failed} (job ", result.detail)
                    self._assert_no_write(runner)
                self.assertEqual(len(self._requests(Path(tmp))), 1)

    def _full_rollup_pr(self, conclusion: str) -> dict[str, Any]:
        pr = self._pr()
        pr["mergeStateStatus"] = "CLEAN"
        pr["statusCheckRollup"] += [
            {"name": name, "status": "COMPLETED", "conclusion": conclusion}
            for name in ("Smoke acceptance", "Service suites")
        ]
        return pr

    def test_green_rollup_never_replaces_bound_job_proof_at_either_gate(self) -> None:
        skipped = self._jobs(
            **{
                "Smoke acceptance": "skipped",
                "Test sweep (shard 1)": "skipped",
                "Service suites": "skipped",
            }
        )
        green = self._jobs(
            **{"Service suites": "success", "Test sweep (shard 1)": "success"}
        )
        bound = self._run()["pull_requests"][0]
        success = self._failed_run(20, conclusion="success")
        cases = [
            ("skipped jobs, skipped rollup", "SKIPPED", success, skipped),
            ("skipped jobs, green rollup", "SUCCESS", success, skipped),
        ] + [
            (
                label,
                "SUCCESS",
                {**success, "pull_requests": [{**bound, **change}]},
                green,
            )
            for label, change in (
                ("other base", {"base": {"ref": "master"}}),
                ("other PR", {"number": 45}),
            )
        ]
        for label, rollup, run, jobs in cases:
            pr = self._full_rollup_pr(rollup)
            with self.subTest(label), tempfile.TemporaryDirectory() as tmp:
                runner = self._runner(runs=[run], jobs=jobs, pr=pr)
                result = self._integrate(runner, Path(tmp))
                self.assertEqual(result.action, "waiting", result.detail)
                self.assertEqual(self._requests(Path(tmp)), [])
                self._assert_no_write(runner)

                gate = approved_gate()
                candidate = auto_integrator.TaskCandidate(
                    task_id="ABC-001",
                    title="Ready",
                    owner="Codex",
                    reviewer="Claude",
                    branch=self.BRANCH,
                    repository_slug=self.REPO,
                )
                with self.assertRaises(
                    auto_integrator.FinalMergeRevalidationError
                ) as ctx:
                    auto_integrator.revalidate_before_merge(
                        candidate,
                        auto_integrator.Settings(),
                        self._runner(runs=[run], jobs=jobs, pr=pr),
                        root=REPO_ROOT,
                        status_root=REPO_ROOT,
                        canonical_state_file=None,
                        prior_gate=gate,
                        prior_decision=gate.decide(
                            candidate, pr, auto_integrator.Settings()
                        ),
                        prior_pr_number=44,
                        config=self.CONFIG,
                    )
                self.assertEqual(ctx.exception.reason, "final-ci-not-green")

    def _published_failure_pr(self, merge_state: str = "BLOCKED") -> dict[str, Any]:
        pr = self._pr()
        pr["mergeStateStatus"] = merge_state
        url = f"https://github.com/{self.REPO}/actions/runs/{self.RUN_ID}"
        pr["statusCheckRollup"] += [
            {"context": name, "state": state, "targetUrl": url}
            for name, state in (
                ("Smoke acceptance", "SUCCESS"),
                ("Service suites", "FAILURE"),
            )
        ]
        return pr

    def _revalidate_reason(self, runner: FakeRunner, pr: Mapping[str, Any]) -> Any:
        gate = approved_gate()
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch=self.BRANCH,
            repository_slug=self.REPO,
        )
        with self.assertRaises(auto_integrator.FinalMergeRevalidationError) as ctx:
            auto_integrator.revalidate_before_merge(
                candidate,
                auto_integrator.Settings(),
                runner,
                root=REPO_ROOT,
                status_root=REPO_ROOT,
                canonical_state_file=None,
                prior_gate=gate,
                prior_decision=gate.decide(candidate, pr, auto_integrator.Settings()),
                prior_pr_number=44,
                config=self.CONFIG,
            )
        return ctx.exception

    def test_published_failure_waits_while_latest_attempt_is_not_proven(self) -> None:
        pr = self._published_failure_pr()
        cases = [
            (status, [self._failed_run(1, run_attempt=2, status=status, conclusion=None)])
            for status in ("queued", "in_progress")
        ] + [
            ("no run", []),
            ("newer success", [self._failed_run(1, run_attempt=2, conclusion="success")]),
            ("query truncated", {"total_count": 2, "workflow_runs": []}),
        ]
        for label, runs in cases:
            with self.subTest(label), tempfile.TemporaryDirectory() as tmp:
                runner = self._runner(runs=runs, pr=pr)
                result = self._integrate(runner, Path(tmp))
                self.assertEqual(result.action, "waiting", result.detail)
                self.assertEqual(self._requests(Path(tmp)), [])
                self.assertEqual(runner.branch_ci_dispatches, [])
                self._assert_no_write(runner)
                self.assertTrue(self._actions_queries(runner))
                error = self._revalidate_reason(self._runner(runs=runs, pr=pr), pr)
                self.assertEqual(error.reason, "final-ci-not-green")
                self.assertTrue(error.waiting)

    def test_published_failure_of_the_latest_attempt_stays_red(self) -> None:
        pr = self._published_failure_pr()
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._runner(pr=pr)
            result = self._integrate(runner, Path(tmp))
            self.assertEqual(result.action, "blocked", result.detail)
            self.assertEqual(len(self._requests(Path(tmp))), 1)
            self._assert_no_write(runner)
        error = self._revalidate_reason(self._runner(pr=pr), pr)
        self.assertEqual(error.reason, "final-ci-red")

    def test_other_red_checks_are_not_excused_by_a_running_attempt(self) -> None:
        running = [self._failed_run(1, run_attempt=2, status="queued", conclusion=None)]
        for extra in (
            {"name": "Commit trailers", "status": "COMPLETED", "conclusion": "FAILURE"},
            {"name": "Service suites", "status": "COMPLETED", "conclusion": "FAILURE"},
            {"context": "Smoke acceptance", "state": "FAILURE"},
        ):
            pr = self._published_failure_pr()
            pr["statusCheckRollup"].append(extra)
            with self.subTest(extra=extra), tempfile.TemporaryDirectory() as tmp:
                runner = self._runner(runs=running, pr=pr)
                result = self._integrate(runner, Path(tmp))
                self.assertEqual(result.action, "blocked", result.detail)
                self.assertEqual(len(self._requests(Path(tmp))), 1)
                error = self._revalidate_reason(self._runner(runs=running, pr=pr), pr)
                self.assertEqual(error.reason, "final-ci-red")

    def test_published_failure_with_publish_only_rerun_recovers_publication(self) -> None:
        pr = self._published_failure_pr()
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._recovery_runner(
                runs=[self._failed_run(30, run_attempt=1)],
                jobs=self._publish_jobs(),
                pr=pr,
            )
            result = self._integrate(runner, Path(tmp))
            self.assertEqual(result.action, "waiting", result.detail)
            self.assertEqual(self._requests(Path(tmp)), [])
            self.assertEqual(len(runner.reruns), 1)
            self.assertEqual(runner.branch_ci_dispatches, [])

    def test_merge_lock_reads_failed_run_jobs_once(self) -> None:
        pr = self._full_rollup_pr("SUCCESS")
        runner = self._runner(runs=[self._failed_run(3)], jobs=self._jobs(), pr=pr)
        healthy = runner.run
        reads = {"n": 0}

        def run(args: Sequence[str], **kwargs: Any):
            if "/attempts/" in str(args[-1]):
                reads["n"] += 1
                if reads["n"] == 1:
                    raise auto_integrator.github_review_bridge.GitHubReviewBridgeError(
                        "HTTP 503"
                    )
            return healthy(args, **kwargs)

        runner.run = run
        error = self._revalidate_reason(runner, pr)
        self.assertEqual(reads["n"], 1)
        self.assertEqual(error.reason, "final-ci-not-green")
        self.assertTrue(error.waiting)

    def test_unknown_merge_state_waits_at_both_gates(self) -> None:
        pr = self._full_rollup_pr("SUCCESS")
        pr["mergeStateStatus"] = "UNKNOWN"
        runs = [self._failed_run(20, conclusion="success")]
        jobs = self._jobs(
            **{"Service suites": "success", "Test sweep (shard 1)": "success"}
        )
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._runner(runs=runs, jobs=jobs, pr=pr)
            result = self._integrate(runner, Path(tmp))
            self.assertEqual(result.action, "waiting", result.detail)
            self.assertIn("UNKNOWN", result.detail)
            self.assertEqual(self._requests(Path(tmp)), [])
            self._assert_no_write(runner)
        error = self._revalidate_reason(self._runner(runs=runs, jobs=jobs, pr=pr), pr)
        self.assertEqual(error.reason, "final-merge-state-not-direct")
        self.assertTrue(error.waiting)

    def test_one_failed_job_read_waits_instead_of_redispatching(self) -> None:
        for label, jobs, failing_read, action in (
            ("test failure", self._jobs(), 1, "blocked"),
            ("publish only", self._publish_jobs(), 1, "waiting"),
            ("publish only", self._publish_jobs(), 2, "waiting"),
        ):
            with self.subTest(label, read=failing_read), tempfile.TemporaryDirectory() as tmp:
                runner = self._recovery_runner(runs=[self._failed_run(30)], jobs=jobs)
                healthy = runner.run
                reads = {"n": 0}

                def run(args: Sequence[str], **kwargs: Any):
                    if "/attempts/" in str(args[-1]):
                        reads["n"] += 1
                        if reads["n"] == failing_read:
                            raise auto_integrator.github_review_bridge.GitHubReviewBridgeError(
                                "HTTP 503"
                            )
                    return healthy(args, **kwargs)

                runner.run = run
                first = self._integrate(runner, Path(tmp))
                self.assertEqual(runner.dispatches, [])
                self.assertEqual(runner.branch_ci_dispatches, [])
                if failing_read == 1:
                    self.assertEqual(first.action, "waiting", first.detail)
                    self.assertEqual(self._requests(Path(tmp)), [])
                    self.assertEqual(runner.reruns, [])
                second = self._integrate(runner, Path(tmp))
                self.assertEqual(second.action, action, second.detail)
                self.assertEqual(runner.branch_ci_dispatches, [])
                self.assertEqual(len(self._requests(Path(tmp))), int(action == "blocked"))

    def test_unrelated_newer_same_sha_run_does_not_hide_a_proven_failure(self) -> None:
        for age in (30, 1440):
            other = self._failed_run(
                1,
                id=self.RUN_ID + 1,
                run_started_at="2026-12-27T05:00:00Z",
                head_branch="task/OTHER",
                display_title=f"Branch CI Gate PR#45 {APPROVED_HEAD}",
                conclusion="success",
            )
            with self.subTest(age=age), tempfile.TemporaryDirectory() as tmp:
                runner = self._runner(runs=[self._failed_run(age), other])
                result = self._integrate(runner, Path(tmp))
                self.assertEqual(result.action, "blocked", result.detail)
                self.assertEqual(len(self._requests(Path(tmp))), 1)
                self._assert_no_write(runner)

    def test_runs_without_a_verdict_are_cooled_down_and_bounded(self) -> None:
        jobs: list[dict[str, Any]] = []
        for conclusion in ("startup_failure", "cancelled", "stale"):
            for count, age, action, dispatched in (
                (1, 1, "waiting", 0),
                (1, 30, "waiting", 1),
                (3, 30, "blocked", 0),
            ):
                runs = [
                    self._failed_run(
                        age + 30 * index,
                        id=self.RUN_ID - index,
                        conclusion=conclusion,
                        run_started_at=f"2026-12-27T0{5 - index}:00:00Z",
                    )
                    for index in range(count)
                ]
                with self.subTest(conclusion, count=count, age=age), tempfile.TemporaryDirectory() as tmp:
                    runner = self._runner(
                        runs=runs, jobs={"total_count": 0, "jobs": jobs}
                    )
                    result = self._integrate(runner, Path(tmp))
                    self.assertEqual(result.action, action, result.detail)
                    self.assertEqual(len(runner.branch_ci_dispatches), dispatched)
                    self.assertEqual(self._requests(Path(tmp)), [])

    def test_query_error_waits_as_unknown(self) -> None:
        runner = self._runner()
        healthy = runner.run

        def run(args: Sequence[str], **kwargs: Any):
            if "/actions/workflows/" in str(args[-1]):
                raise auto_integrator.CommandFailure(args, 1, "HTTP 502 Bad Gateway")
            return healthy(args, **kwargs)

        runner.run = run
        with tempfile.TemporaryDirectory() as tmp:
            result = self._integrate(runner, Path(tmp))
            self.assertEqual(self._requests(Path(tmp)), [])
        self.assertEqual(result.action, "waiting")
        self.assertIn("state is unknown", result.detail)

    def test_superseded_running_check_is_not_returned(self) -> None:
        pr = self._pr()
        for start, state in (("03:00", "IN_PROGRESS"), ("04:00", "COMPLETED")):
            pr["statusCheckRollup"].append(
                {
                    "__typename": "CheckRun",
                    "workflowName": "PR Fast CI",
                    "name": "Commit trailers",
                    "status": state,
                    "conclusion": "SUCCESS" if state == "COMPLETED" else "",
                    "startedAt": f"2026-12-27T{start}:00Z",
                    "detailsUrl": "https://github.com/x/y/actions/runs/7/job/1",
                }
            )
        pr["statusCheckRollup"] = [
            item
            for item in pr["statusCheckRollup"]
            if "__typename" in item or item.get("name") != "Commit trailers"
        ]
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._runner(pr=pr)
            result = self._integrate(runner, Path(tmp))
            self.assertEqual(result.action, "waiting", result.detail)
            self.assertEqual(self._requests(Path(tmp)), [])
        self.assertEqual(self._actions_queries(runner), [])
        self._assert_no_write(runner)

    def test_reported_unfinished_check_spends_no_query(self) -> None:
        for name in ("Service suites (misc)", "Service suites"):
            pr = self._pr()
            pr["statusCheckRollup"].append({"name": name, "status": "IN_PROGRESS"})
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                runner = self._runner(pr=pr)
                result = self._integrate(runner, Path(tmp))
                self.assertEqual(result.action, "waiting", result.detail)
                self.assertEqual(self._actions_queries(runner), [])

    def test_unchanged_cache_hit_spends_no_query(self) -> None:
        pr = self._pr()
        pr["url"] = f"https://github.com/{self.REPO}/pull/44"
        for label, runs, expected_queries, expected_dispatches in (
            (
                "active_run",
                [self._run(status="in_progress", conclusion=None)],
                [2, 0],
                0,
            ),
            # A dispatch adds the one pre-dispatch confirmation read.
            ("missing_run", [], [3, 0], 1),
        ):
            with self.subTest(label):
                cache = auto_integrator.PrObservationCache()
                queries = []
                dispatches = 0
                for _ in range(2):
                    runner = self._runner(runs=runs, pr=pr)
                    healthy = runner.run

                    def run(args: Sequence[str], healthy=healthy, runner=runner, **kwargs: Any):
                        command = [str(arg) for arg in args]
                        if command[:3] == ["gh", "api", "-i"]:
                            runner.commands.append(command)
                            if "-H" in command:
                                return completed(
                                    command,
                                    stdout="HTTP/2.0 304 Not Modified\n\n",
                                    returncode=1,
                                )
                            return GitHubApiQuotaBudgetTests._rest_response_for_pr(command, pr)
                        return healthy(args, **kwargs)

                    runner.run = run
                    with tempfile.TemporaryDirectory() as tmp:
                        result = self._integrate(runner, Path(tmp), observation_cache=cache)
                    self.assertEqual(result.action, "waiting", result.detail)
                    queries.append(len(self._actions_queries(runner)))
                    dispatches += len(runner.branch_ci_dispatches)
                self.assertEqual(queries, expected_queries)
                self.assertEqual(dispatches, expected_dispatches)

    def test_all_green_full_ci_waits_when_rollup_unreported_and_merges_when_green(
        self,
    ) -> None:
        from datetime import datetime, timedelta, timezone

        ts = lambda age_m: (
            (datetime.now(timezone.utc) - timedelta(minutes=age_m))
            .isoformat()
            .replace("+00:00", "Z")
        )
        green_run = self._run(
            status="completed",
            conclusion="success",
            created_at=ts(20),
            updated_at=ts(5),
        )
        green_jobs = self._jobs(
            **{"Service suites": "success", "Test sweep (shard 1)": "success"}
        )

        # (1) 5 pre-review checks green + BLOCKED + full CI run succeeded -> wait (never merge while BLOCKED).
        with tempfile.TemporaryDirectory() as tmp:
            wait_runner = self._runner(runs=[green_run], jobs=green_jobs, pr=self._pr())
            wait_res = self._integrate(wait_runner, Path(tmp))
            self.assertEqual(wait_res.action, "waiting", wait_res.detail)
            self.assertIn("checks are pending", wait_res.detail)
            self.assertEqual(wait_runner.branch_ci_dispatches, [])
            self.assertEqual(self._requests(Path(tmp)), [])
            self._assert_no_write(wait_runner)

        # (2) 5 pre-review checks green + CLEAN + confirmed succeeded PR-bound full CI jobs -> passes BOTH gates & merges.
        five_clean_pr = self._pr()
        five_clean_pr["mergeStateStatus"] = "CLEAN"
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch=self.BRANCH,
            repository_slug=self.REPO,
            raw_task={
                "generation": 1,
                "delivery_binding": {"pr": 44, "head_sha": APPROVED_HEAD},
            },
        )
        gate = approved_gate()
        prior_decision = gate.decide(candidate, five_clean_pr, auto_integrator.Settings())
        five_reval_runner = self._runner(runs=[green_run], jobs=green_jobs, pr=five_clean_pr)
        _, _, five_checks = auto_integrator.revalidate_before_merge(
            candidate,
            auto_integrator.Settings(),
            five_reval_runner,
            root=REPO_ROOT,
            status_root=REPO_ROOT,
            canonical_state_file=None,
            prior_gate=gate,
            prior_decision=prior_decision,
            prior_pr_number=44,
            config=self.CONFIG,
        )
        self.assertEqual(five_checks.state, "green")
        self.assertTrue(any("/attempts/1/jobs" in q for q in self._actions_queries(five_reval_runner)))

        five_merge_runner = self._runner(runs=[green_run], jobs=green_jobs, pr=five_clean_pr)
        with tempfile.TemporaryDirectory() as tmp:
            five_merge_res = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(
                    status_identity_sha256="d" * 64,
                    command_runtime_sha="b" * 40,
                ),
                five_merge_runner,
                status_root=Path(tmp),
                execute=False,
                gate=gate,
                config=self.CONFIG,
            )
            self.assertEqual(five_merge_res.action, "would_merge", five_merge_res.detail)
            self.assertEqual(five_merge_runner.branch_ci_dispatches, [])
            self.assertEqual(self._requests(Path(tmp)), [])
            jobs_queries = [q for q in self._actions_queries(five_merge_runner) if "/attempts/1/jobs" in q]
            self.assertEqual(len(jobs_queries), 2)

        # (3) Full 7-item StatusContext rollup green + CLEAN + confirmed succeeded PR-bound full CI run -> merges.
        full_green_pr = self._pr()
        full_green_pr["mergeStateStatus"] = "CLEAN"
        full_green_pr["statusCheckRollup"] = full_green_pr["statusCheckRollup"] + [
            {"__typename": "StatusContext", "context": "Smoke acceptance", "state": "SUCCESS"},
            {"__typename": "StatusContext", "context": "Service suites", "state": "SUCCESS"},
        ]
        prior_decision = gate.decide(candidate, full_green_pr, auto_integrator.Settings())
        reval_runner = self._runner(runs=[green_run], jobs=green_jobs, pr=full_green_pr)
        _, _, fresh_checks = auto_integrator.revalidate_before_merge(
            candidate,
            auto_integrator.Settings(),
            reval_runner,
            root=REPO_ROOT,
            status_root=REPO_ROOT,
            canonical_state_file=None,
            prior_gate=gate,
            prior_decision=prior_decision,
            prior_pr_number=44,
            config=self.CONFIG,
        )
        self.assertEqual(fresh_checks.state, "green")

        merge_runner = self._runner(runs=[green_run], jobs=green_jobs, pr=full_green_pr)
        with tempfile.TemporaryDirectory() as tmp:
            merge_res = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(
                    status_identity_sha256="d" * 64,
                    command_runtime_sha="b" * 40,
                ),
                merge_runner,
                status_root=Path(tmp),
                execute=False,
                gate=gate,
                config=self.CONFIG,
            )
            self.assertEqual(merge_res.action, "would_merge", merge_res.detail)
            self.assertEqual(merge_runner.branch_ci_dispatches, [])
            self.assertEqual(self._requests(Path(tmp)), [])

    def test_five_item_rollup_clean_advances_and_merges_with_strict_job_proof(
        self,
    ) -> None:
        from datetime import datetime, timedelta, timezone

        ts = lambda age_m: (
            (datetime.now(timezone.utc) - timedelta(minutes=age_m))
            .isoformat()
            .replace("+00:00", "Z")
        )
        green_run = self._run(
            status="completed",
            conclusion="success",
            created_at=ts(20),
            updated_at=ts(5),
        )
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch=self.BRANCH,
            repository_slug=self.REPO,
            raw_task={
                "generation": 1,
                "delivery_binding": {"pr": 44, "head_sha": APPROVED_HEAD},
            },
        )
        gate = approved_gate()
        settings = auto_integrator.Settings(
            status_identity_sha256="d" * 64,
            command_runtime_sha="b" * 40,
        )

        # (a) Non-docs-only PR: execute=True emits exact-head PUT /pulls/44/merge, querying jobs in BOTH gates.
        five_clean_pr = self._pr()
        five_clean_pr["mergeStateStatus"] = "CLEAN"
        standard_jobs = self._jobs(
            **{"Service suites": "success", "Test sweep (shard 1)": "success"}
        )
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._runner(runs=[green_run], jobs=standard_jobs, pr=five_clean_pr)
            res = self._integrate(runner, Path(tmp))
            self.assertEqual(res.action, "merged", res.detail)
            self.assertEqual(runner.branch_ci_dispatches, [])
            self.assertEqual(self._requests(Path(tmp)), [])
            jobs_queries = [q for q in self._actions_queries(runner) if "/attempts/1/jobs" in q]
            self.assertEqual(len(jobs_queries), 2)
            merge_cmds = [
                c
                for c in runner.commands
                if c[:4] == ["gh", "api", "--method", "PUT"]
                and f"repos/{self.REPO}/pulls/44/merge" in c
            ]
            self.assertEqual(len(merge_cmds), 1)
            self.assertIn(f"sha={APPROVED_HEAD}", merge_cmds[0])

        # (b) Docs-only PR: core legs skipped + Classify docs-only change proven -> advances/merges.
        docs_jobs = self._jobs(
            **{
                "Service suites": "success",
                "Test sweep (shard 1)": "skipped",
                "Classify docs-only change": "success",
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            docs_runner = self._runner(runs=[green_run], jobs=docs_jobs, pr=five_clean_pr)
            docs_res = self._integrate(docs_runner, Path(tmp))
            self.assertEqual(docs_res.action, "merged", docs_res.detail)

        # (c) Non-docs-only PR with unmatched Persona Owner Contract skipped + shard 1 succeeded -> advances/merges.
        poc_unmatched_jobs = self._jobs(
            **{
                "Service suites": "success",
                "Test sweep (shard 1)": "success",
                "Persona Owner Contract / Persona provisioning owner contracts": "skipped",
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            poc_runner = self._runner(
                runs=[green_run], jobs=poc_unmatched_jobs, pr=five_clean_pr
            )
            poc_res = self._integrate(poc_runner, Path(tmp))
            self.assertEqual(poc_res.action, "merged", poc_res.detail)

        # (d) Real 7-item StatusContext rollup (publish-dispatch-status output): SUCCESS merges; FAILURE blocks ci-red.
        status_green_pr = self._pr()
        status_green_pr["mergeStateStatus"] = "CLEAN"
        status_green_pr["statusCheckRollup"] = status_green_pr["statusCheckRollup"] + [
            {"__typename": "StatusContext", "context": "Smoke acceptance", "state": "SUCCESS"},
            {"__typename": "StatusContext", "context": "Service suites", "state": "SUCCESS"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            sg_runner = self._runner(runs=[green_run], jobs=standard_jobs, pr=status_green_pr)
            sg_res = auto_integrator.integrate_candidate(
                candidate, settings, sg_runner, status_root=Path(tmp), execute=True, gate=gate, config=self.CONFIG
            )
            self.assertEqual(sg_res.action, "merged", sg_res.detail)

        status_red_pr = self._pr()
        status_red_pr["mergeStateStatus"] = "BLOCKED"
        status_red_pr["statusCheckRollup"] = status_red_pr["statusCheckRollup"] + [
            {"__typename": "StatusContext", "context": "Smoke acceptance", "state": "SUCCESS"},
            {"__typename": "StatusContext", "context": "Service suites", "state": "FAILURE"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            sr_runner = self._runner(runs=[green_run], jobs=standard_jobs, pr=status_red_pr)
            sr_res = auto_integrator.integrate_candidate(
                candidate, settings, sr_runner, status_root=Path(tmp), execute=True, gate=gate, config=self.CONFIG
            )
            self.assertEqual(sr_res.action, "blocked", sr_res.detail)
            self.assertIn("Service suites", sr_res.detail)
            self.assertEqual(len(self._requests(Path(tmp))), 1)
            self._assert_no_write(sr_runner)

    def test_five_item_rollup_negative_counterexamples_never_merge(self) -> None:
        from datetime import datetime, timedelta, timezone

        ts = lambda age_m: (
            (datetime.now(timezone.utc) - timedelta(minutes=age_m))
            .isoformat()
            .replace("+00:00", "Z")
        )
        other = "f" * 40
        foreign = {"full_name": "someone/pantheon"}

        def green_run(**changes: Any) -> dict[str, Any]:
            base_run = {
                "status": "completed",
                "conclusion": "success",
                "created_at": ts(20),
                "updated_at": ts(5),
            }
            base_run.update(changes)
            return self._run(**base_run)

        bound = self._run()["pull_requests"][0]

        def green_jobs(**changes: str) -> list[dict[str, Any]]:
            return self._jobs(
                **{"Service suites": "success", "Test sweep (shard 1)": "success", **changes}
            )

        def job_override(name: str, **changes: Any) -> list[dict[str, Any]]:
            return [
                {**j, **changes} if j["name"] == name else j for j in green_jobs()
            ]

        def step_override(job_name: str, step_name: str, **changes: Any) -> list[dict[str, Any]]:
            out = []
            for j in green_jobs():
                if j["name"] == job_name:
                    steps = [
                        {**s, **changes} if s["name"] == step_name else s
                        for s in j["steps"]
                    ]
                    out.append({**j, "steps": steps})
                else:
                    out.append(j)
            return out

        def with_extra_step(job_name: str, step: dict[str, Any]) -> list[dict[str, Any]]:
            out = []
            for j in green_jobs():
                if j["name"] == job_name:
                    out.append({**j, "steps": [*j["steps"], step]})
                else:
                    out.append(j)
            return out

        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch=self.BRANCH,
            repository_slug=self.REPO,
            raw_task={
                "generation": 1,
                "delivery_binding": {"pr": 44, "head_sha": APPROVED_HEAD},
            },
        )
        gate = approved_gate()

        # Non-mergeable mergeStateStatus with all jobs green must never merge.
        for bad_state in ("BLOCKED", "UNKNOWN", "BEHIND", "DIRTY"):
            pr = self._pr()
            pr["mergeStateStatus"] = bad_state
            prior_decision = gate.decide(candidate, pr, auto_integrator.Settings())
            with self.subTest(merge_state=bad_state), tempfile.TemporaryDirectory() as tmp:
                runner = self._runner(runs=[green_run()], jobs=green_jobs(), pr=pr)
                res = self._integrate(runner, Path(tmp))
                self.assertEqual(res.action, "waiting", res.detail)
                self._assert_no_write(runner)
                reval_runner = self._runner(runs=[green_run()], jobs=green_jobs(), pr=pr)
                with self.assertRaises(auto_integrator.FinalMergeRevalidationError) as ctx:
                    auto_integrator.revalidate_before_merge(
                        candidate,
                        auto_integrator.Settings(),
                        reval_runner,
                        root=REPO_ROOT,
                        status_root=REPO_ROOT,
                        canonical_state_file=None,
                        prior_gate=gate,
                        prior_decision=prior_decision,
                        prior_pr_number=44,
                        config=self.CONFIG,
                    )
                self.assertEqual(ctx.exception.reason, "final-ci-not-green")
                self.assertTrue(ctx.exception.waiting)

        clean_pr = self._pr()
        clean_pr["mergeStateStatus"] = "CLEAN"
        clean_decision = gate.decide(candidate, clean_pr, auto_integrator.Settings())

        cases: dict[str, dict[str, Any]] = {
            "unrun_no_runs": {"runs": [], "jobs": green_jobs()},
            "smoke_skipped": {"runs": [green_run()], "jobs": green_jobs(**{"Smoke acceptance": "skipped"})},
            "smoke_missing": {
                "runs": [green_run()],
                "jobs": [j for j in green_jobs() if j["name"] != "Smoke acceptance"],
            },
            "smoke_unprepared_tree": {
                "runs": [green_run()],
                "jobs": step_override("Smoke acceptance", "Prepare merged PR tree", conclusion="skipped"),
            },
            "suites_skipped": {"runs": [green_run()], "jobs": green_jobs(**{"Service suites": "skipped"})},
            "suites_missing": {
                "runs": [green_run()],
                "jobs": [j for j in green_jobs() if j["name"] != "Service suites"],
            },
            "suites_aggregate_step_skipped": {
                "runs": [green_run()],
                "jobs": step_override("Service suites", "Require every leg to succeed", conclusion="skipped"),
            },
            "suites_poc_step_skipped": {
                "runs": [green_run()],
                "jobs": with_extra_step(
                    "Service suites",
                    {
                        "name": "Require Persona Owner Contract when path-matched",
                        "status": "completed",
                        "conclusion": "skipped",
                    },
                ),
            },
            "shard1_skipped_without_docs_only": {
                "runs": [green_run()],
                "jobs": green_jobs(**{"Test sweep (shard 1)": "skipped"}),
            },
            "shard1_failed_despite_run_success": {
                "runs": [green_run()],
                "jobs": green_jobs(**{"Test sweep (shard 1)": "failure"}),
            },
            "shard1_unprepared_tree": {
                "runs": [green_run()],
                "jobs": step_override("Test sweep (shard 1)", "Prepare merged PR tree", conclusion="failure"),
            },
            "pin_failed": {"runs": [green_run()], "jobs": green_jobs(**{"Pin dispatch merge base": "failure"})},
            "pin_skipped": {"runs": [green_run()], "jobs": green_jobs(**{"Pin dispatch merge base": "skipped"})},
            "pin_step_skipped": {
                "runs": [green_run()],
                "jobs": step_override("Pin dispatch merge base", "Validate PR and pin merge base", conclusion="skipped"),
            },
            "wrong_head": {"runs": [green_run(head_sha=other)], "jobs": green_jobs()},
            "wrong_pr_number": {
                "runs": [green_run(display_title=f"Branch CI Gate PR#45 {APPROVED_HEAD}")],
                "jobs": green_jobs(),
            },
            "wrong_branch": {"runs": [green_run(head_branch="task/OTHER")], "jobs": green_jobs()},
            "wrong_base": {
                "runs": [green_run(pull_requests=[{**bound, "base": {"ref": "master"}}])],
                "jobs": green_jobs(),
            },
            "wrong_repo": {"runs": [green_run(repository=foreign)], "jobs": green_jobs()},
            "pull_request_event": {"runs": [green_run(event="pull_request")], "jobs": green_jobs()},
            "empty_pull_requests": {"runs": [green_run(pull_requests=[])], "jobs": green_jobs()},
            "two_pull_requests": {
                "runs": [green_run(pull_requests=[bound, {**bound, "number": 45}])],
                "jobs": green_jobs(),
            },
            "jobs_from_earlier_attempt": {"runs": [green_run(run_attempt=2)], "jobs": green_jobs()},
            "job_from_other_run": {"runs": [green_run()], "jobs": job_override("Service suites", run_id=self.RUN_ID + 1)},
            "job_from_other_head": {"runs": [green_run()], "jobs": job_override("Smoke acceptance", head_sha=other)},
            "job_still_running": {
                "runs": [green_run()],
                "jobs": job_override("Smoke acceptance", status="in_progress", conclusion=None),
            },
            "truncated_runs": {"runs": {"total_count": 2, "workflow_runs": [green_run()]}, "jobs": green_jobs()},
            "truncated_jobs": {"runs": [green_run()], "jobs": {"total_count": 9, "jobs": green_jobs()}},
            "malformed_jobs": {"runs": [green_run()], "jobs": {"total_count": 0}},
            "tied_run_started_at": {"runs": [green_run(), green_run(id=self.RUN_ID + 1)], "jobs": green_jobs()},
            "other_run_still_running": {
                "runs": [
                    green_run(),
                    green_run(
                        id=self.RUN_ID + 1,
                        run_started_at=ts(2),
                        status="in_progress",
                        conclusion=None,
                    ),
                ],
                "jobs": green_jobs(),
            },
        }
        for label, kwargs in cases.items():
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                runner = self._runner(pr=clean_pr, **kwargs)
                res = self._integrate(runner, Path(tmp))
                self.assertEqual(res.action, "waiting", f"{label}: {res.detail}")
                self._assert_no_write(runner)
                reval_runner = self._runner(pr=clean_pr, **kwargs)
                with self.assertRaises(auto_integrator.FinalMergeRevalidationError) as ctx:
                    auto_integrator.revalidate_before_merge(
                        candidate,
                        auto_integrator.Settings(),
                        reval_runner,
                        root=REPO_ROOT,
                        status_root=REPO_ROOT,
                        canonical_state_file=None,
                        prior_gate=gate,
                        prior_decision=clean_decision,
                        prior_pr_number=44,
                        config=self.CONFIG,
                    )
                self.assertEqual(ctx.exception.reason, "final-ci-not-green", label)
                self.assertTrue(ctx.exception.waiting, label)

        # API 502 error on /jobs fails closed in both gates.
        def make_502_runner() -> FakeRunner:
            r = self._runner(runs=[green_run()], jobs=green_jobs(), pr=clean_pr)
            healthy = r.run

            def run(args: Sequence[str], **kw: Any):
                if "/attempts/" in str(args[-1]) and "/jobs" in str(args[-1]):
                    raise auto_integrator.CommandFailure(args, 1, "HTTP 502 Bad Gateway")
                return healthy(args, **kw)

            r.run = run
            return r

        with tempfile.TemporaryDirectory() as tmp:
            err_runner = make_502_runner()
            err_res = self._integrate(err_runner, Path(tmp))
            self.assertEqual(err_res.action, "waiting", err_res.detail)
            self._assert_no_write(err_runner)
            with self.assertRaises(auto_integrator.FinalMergeRevalidationError) as ctx:
                auto_integrator.revalidate_before_merge(
                    candidate,
                    auto_integrator.Settings(),
                    make_502_runner(),
                    root=REPO_ROOT,
                    status_root=REPO_ROOT,
                    canonical_state_file=None,
                    prior_gate=gate,
                    prior_decision=clean_decision,
                    prior_pr_number=44,
                    config=self.CONFIG,
                )
            self.assertEqual(ctx.exception.reason, "final-ci-not-green")
            self.assertTrue(ctx.exception.waiting)

    def test_standalone_confirmed_full_ci_failure_without_pre_fetched_runs(self) -> None:
        runner = self._runner()
        failure, reason = auto_integrator.confirmed_full_ci_failure(
            auto_integrator.GitHubJsonCommandRunner(runner, root=REPO_ROOT),
            repository=self.REPO,
            pr_number=44,
            head_sha=APPROVED_HEAD,
            head_branch=self.BRANCH,
            base="dev",
            required_contexts=self.CONFIG["branch_workflow"]["task_pr"]["required_status_checks"],
        )
        self.assertEqual(reason, "")
        assert failure is not None
        self.assertIn(f"{self.RUN_ID}/1 failed required Service suites", failure)
        self.assertEqual(len(self._actions_queries(runner)), 2)

    def test_timed_out_full_ci_returns_ci_red_and_fails_final_revalidation(self) -> None:
        from datetime import datetime, timedelta, timezone

        ts = lambda age_m: (
            (datetime.now(timezone.utc) - timedelta(minutes=age_m))
            .isoformat()
            .replace("+00:00", "Z")
        )
        timed_out_run = self._run(
            status="completed",
            conclusion="timed_out",
            created_at=ts(45),
            updated_at=ts(25),
        )
        timed_out_jobs = self._jobs(
            **{"Service suites": "timed_out", "Test sweep (shard 1)": "timed_out"}
        )
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._runner(runs=[timed_out_run], jobs=timed_out_jobs)
            result = self._integrate(runner, Path(tmp))
            self.assertEqual(result.action, "blocked", result.detail)
            self.assertIn(f"{self.RUN_ID}/1 failed required Service suites", result.detail)
            self.assertEqual(runner.branch_ci_dispatches, [])
            self._assert_no_write(runner)
            requests = self._requests(Path(tmp))
            self.assertEqual(len(requests), 1)
            request = json.loads(requests[0].read_text(encoding="utf-8"))
            self.assertEqual(request["reason"], "ci-red")
            self.assertEqual(request["head_sha"], APPROVED_HEAD)

        full_green_pr = self._pr()
        full_green_pr["mergeStateStatus"] = "CLEAN"
        full_green_pr["statusCheckRollup"] = full_green_pr["statusCheckRollup"] + [
            {"name": "Smoke acceptance", "conclusion": "SUCCESS", "status": "COMPLETED"},
            {"name": "Service suites", "conclusion": "SUCCESS", "status": "COMPLETED"},
        ]
        candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch=self.BRANCH,
            repository_slug=self.REPO,
            raw_task={
                "generation": 1,
                "delivery_binding": {"pr": 44, "head_sha": APPROVED_HEAD},
            },
        )
        gate = approved_gate()
        prior_decision = gate.decide(candidate, full_green_pr, auto_integrator.Settings())
        reval_runner = self._runner(
            runs=[timed_out_run], jobs=timed_out_jobs, pr=full_green_pr
        )
        with self.assertRaises(auto_integrator.FinalMergeRevalidationError) as ctx:
            auto_integrator.revalidate_before_merge(
                candidate,
                auto_integrator.Settings(),
                reval_runner,
                root=REPO_ROOT,
                status_root=REPO_ROOT,
                canonical_state_file=None,
                prior_gate=gate,
                prior_decision=prior_decision,
                prior_pr_number=44,
                config=self.CONFIG,
            )
        self.assertEqual(ctx.exception.reason, "final-ci-red")
        self.assertFalse(ctx.exception.waiting)


class FullCiPostApprovalDispatchTests(unittest.TestCase):
    """Unreported Smoke acceptance / Service suites wait and dispatch instead of ci-red."""

    REQUIRED = (
        "Commit trailers",
        "Runtime mirror guard",
        "Smoke acceptance",
        "Service suites",
        "Pantheon canonical review gate",
    )

    @staticmethod
    def _bound_runs(*runs: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Complete run records so job evidence can be bound to PR #777."""

        repo = {"full_name": "ajoe734/pantheon"}
        return [
            {
                "run_attempt": 1,
                "run_started_at": run["created_at"],
                "path": ".github/workflows/branch-ci.yml",
                "repository": repo,
                "head_repository": repo,
                "pull_requests": [
                    {
                        "number": 777,
                        "head": {"sha": APPROVED_HEAD, "ref": run["head_branch"]},
                        "base": {"ref": "dev"},
                    }
                ],
                **run,
            }
            for run in runs
        ]

    @staticmethod
    def _failed_shard_jobs(run_id: int) -> list[dict[str, Any]]:
        return [
            {**job, "run_id": run_id}
            for job in DispatchedFullCiFailureTests._jobs()
        ]

    @staticmethod
    def _green_jobs(run_id: int) -> list[dict[str, Any]]:
        return [
            {**job, "run_id": run_id}
            for job in DispatchedFullCiFailureTests._jobs(
                **{"Service suites": "success", "Test sweep (shard 1)": "success"}
            )
        ]

    def _fast_only_rollup(self) -> list[dict[str, Any]]:
        return [
            {
                "__typename": "CheckRun",
                "name": "Commit trailers",
                "workflowName": "PR Fast CI",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "isRequired": True,
            },
            {
                "__typename": "CheckRun",
                "name": "Runtime mirror guard",
                "workflowName": "PR Fast CI",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "isRequired": True,
            },
            {
                "__typename": "CheckRun",
                "name": "PR fast checks",
                "workflowName": "PR Fast CI",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "isRequired": False,
            },
            {
                "__typename": "StatusContext",
                "context": "Pantheon canonical review gate",
                "state": "SUCCESS",
                "isRequired": True,
            },
        ]

    def test_unreported_full_ci_is_pending_never_red(self) -> None:
        summary = auto_integrator.integration_status_rollup(
            self._fast_only_rollup(),
            review_bridge_is_required=True,
            required_contexts=self.REQUIRED,
        )
        self.assertEqual(summary.state, "pending")
        self.assertEqual(summary.failing, ())
        self.assertEqual(summary.pending, ("Smoke acceptance", "Service suites"))
        self.assertEqual(
            auto_integrator.missing_full_ci_contexts(self._fast_only_rollup(), self.REQUIRED),
            ["Smoke acceptance", "Service suites"],
        )
        self.assertFalse(auto_integrator.has_full_ci_check_in_rollup(self._fast_only_rollup()))

    def test_has_full_ci_check_in_rollup_is_diagnostic_only_and_not_pr_bound(self) -> None:
        for check in (
            {
                "__typename": "CheckRun",
                "name": "Service suites (postgres)",
                "workflowName": "Branch CI Gate",
                "status": "IN_PROGRESS",
                "conclusion": "",
                "isRequired": False,
            },
            {
                "__typename": "CheckRun",
                "name": "Pin dispatch merge base",
                "workflowName": "Branch CI Gate",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "isRequired": False,
            },
        ):
            with self.subTest(check=check["name"]):
                rollup = self._fast_only_rollup() + [check]
                self.assertTrue(auto_integrator.has_full_ci_check_in_rollup(rollup))

        # Rollup presence MUST NOT skip PR-bound inspection in integrate_candidate.
        candidate = auto_integrator.TaskCandidate(
            task_id="T-DIAG-ONLY",
            title="Diagnostic rollup",
            owner="Antigravity",
            reviewer="Codex",
            branch="task/T-DIAG-ONLY",
        )
        pr = green_pr(number=777, task_id="T-DIAG-ONLY")
        pr["url"] = "https://github.com/ajoe734/pantheon/pull/777"
        pr["mergeStateStatus"] = "BLOCKED"
        pr["statusCheckRollup"] = self._fast_only_rollup() + [
            {
                "__typename": "CheckRun",
                "name": "Pin dispatch merge base",
                "workflowName": "Branch CI Gate",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "isRequired": False,
            }
        ]
        gate = approved_gate(
            task_id="T-DIAG-ONLY",
            pr_number=777,
            owner="Antigravity",
            reviewer="Codex",
        )
        cfg = {
            "review_gate": {
                "github_review_bridge_required": True,
                "github_review_identity": "shared",
            },
            "branch_workflow": {"task_pr": {"required_status_checks": list(self.REQUIRED)}},
        }
        runner = FakeRunner(pr=pr, branch_ci_runs=[])
        result = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=False,
            gate=gate,
            config=cfg,
        )
        self.assertEqual(result.action, "waiting")
        self.assertIn("would dispatch Branch CI Gate", result.detail)

    def test_outstanding_full_ci_dispatch_wait_matches_pr_head_and_is_unknown_safe(self) -> None:
        head = "a" * 40
        now = 1_800_000_000.0
        from datetime import datetime, timezone

        def ts(age_seconds: int) -> str:
            return datetime.fromtimestamp(now - age_seconds, tz=timezone.utc).isoformat().replace("+00:00", "Z")

        class FakeJsonRunner:
            def __init__(self, runs: Any, *, query_error: str = "") -> None:
                self.runs = runs
                self.query_error = query_error

            def run_json(self, args: Sequence[str], **kwargs: Any) -> Any:
                joined = " ".join(str(a) for a in args)
                if "actions/workflows?per_page=100" in joined:
                    return {
                        "workflows": [
                            {"id": 12345, "name": "Branch CI Gate", "state": "active"}
                        ]
                    }
                if self.query_error:
                    raise RuntimeError(self.query_error)
                if isinstance(self.runs, list):
                    return {"workflow_runs": self.runs}
                return self.runs

        binding = auto_integrator.github_review_bridge.ReviewBinding(
            pr=777, head_sha=head, head_branch="task/T-777", base="dev"
        )

        # Active runs continue to deduplicate unconditionally at and beyond 90m.
        for status in ("queued", "pending", "in_progress", "requested", "waiting"):
            for age_minutes in (89, 90, 100, 170):
                with self.subTest(status=status, age_minutes=age_minutes):
                    run_payload = [
                        {
                            "id": 1,
                            "head_sha": head,
                            "display_title": f"Branch CI Gate PR#777 {head}",
                            "status": status,
                            "created_at": ts(age_minutes * 60),
                        }
                    ]
                    self.assertEqual(
                        auto_integrator.inspect_full_ci_dispatch_state(
                            FakeJsonRunner(run_payload),
                            repository="ajoe734/pantheon",
                            binding=binding,
                            now=now,
                        ).status,
                        "dispatched",
                    )
                    self.assertIsNotNone(
                        auto_integrator.outstanding_full_ci_dispatch_wait(
                            FakeJsonRunner(run_payload),
                            repository="ajoe734/pantheon",
                            head_sha=head,
                            pr_number=777,
                            head_branch="task/T-777",
                            now=now,
                        )
                    )
        # Unconfirmed/non-terminal status at 120m -> unknown (never not_dispatched).
        for label, extra in (
            ("empty_status", {"status": "", "conclusion": None}),
            ("action_required", {"status": "action_required", "conclusion": None}),
            ("completed_empty_conclusion", {"status": "completed", "conclusion": ""}),
        ):
            with self.subTest(unconfirmed=label):
                run_payload = [
                    {
                        "id": 9,
                        "head_sha": head,
                        "display_title": f"Branch CI Gate PR#777 {head}",
                        "created_at": ts(120 * 60),
                        **extra,
                    }
                ]
                self.assertEqual(
                    auto_integrator.inspect_full_ci_dispatch_state(
                        FakeJsonRunner(run_payload),
                        repository="ajoe734/pantheon",
                        binding=binding,
                        now=now,
                    ).status,
                    "unknown",
                )
                self.assertIsNotNone(
                    auto_integrator.outstanding_full_ci_dispatch_wait(
                        FakeJsonRunner(run_payload),
                        repository="ajoe734/pantheon",
                        head_sha=head,
                        pr_number=777,
                        head_branch="task/T-777",
                        now=now,
                    )
                )
        # Terminal failure uses updated_at (fallback created_at) for cooldown.
        self.assertEqual(
            auto_integrator.inspect_full_ci_dispatch_state(
                FakeJsonRunner(
                    [
                        {
                            "id": 10,
                            "head_sha": head,
                            "display_title": f"Branch CI Gate PR#777 {head}",
                            "status": "completed",
                            "conclusion": "failure",
                            "created_at": ts(7200),
                            "updated_at": ts(120),
                        }
                    ]
                ),
                repository="ajoe734/pantheon",
                binding=binding,
                now=now,
            ).status,
            "dispatched",
        )
        self.assertEqual(
            auto_integrator.inspect_full_ci_dispatch_state(
                FakeJsonRunner(
                    [
                        {
                            "id": 11,
                            "head_sha": head,
                            "display_title": f"Branch CI Gate PR#777 {head}",
                            "status": "completed",
                            "conclusion": "failure",
                            "created_at": ts(7200),
                            "updated_at": ts(1200),
                        }
                    ]
                ),
                repository="ajoe734/pantheon",
                binding=binding,
                now=now,
            ).status,
            "not_dispatched",
        )
        # Succeeded run -> dispatched
        self.assertEqual(
            auto_integrator.inspect_full_ci_dispatch_state(
                FakeJsonRunner([{"id": 4, "head_sha": head, "display_title": f"Branch CI Gate PR#777 {head}", "status": "completed", "conclusion": "success", "created_at": ts(3600)}]),
                repository="ajoe734/pantheon",
                binding=binding,
                now=now,
            ).status,
            "dispatched",
        )
        # Different PR number sharing same head_sha -> not_dispatched
        self.assertEqual(
            auto_integrator.inspect_full_ci_dispatch_state(
                FakeJsonRunner([{"id": 5, "head_sha": head, "display_title": f"Branch CI Gate PR#888 {head}", "status": "queued", "created_at": ts(60)}]),
                repository="ajoe734/pantheon",
                binding=binding,
                now=now,
            ).status,
            "not_dispatched",
        )
        # Recently completed failed run (< 10m) -> dispatched (wait cooldown)
        self.assertIsNotNone(
            auto_integrator.outstanding_full_ci_dispatch_wait(
                FakeJsonRunner([{"id": 2, "head_sha": head, "display_title": f"Branch CI Gate PR#777 {head}", "status": "completed", "conclusion": "failure", "created_at": ts(120)}]),
                repository="ajoe734/pantheon",
                head_sha=head,
                pr_number=777,
                head_branch="task/T-777",
                now=now,
            )
        )
        # Stale completed failed run (> 10m) -> not_dispatched (allow retry)
        self.assertIsNone(
            auto_integrator.outstanding_full_ci_dispatch_wait(
                FakeJsonRunner([{"id": 3, "head_sha": head, "display_title": f"Branch CI Gate PR#777 {head}", "status": "completed", "conclusion": "failure", "created_at": ts(1200)}]),
                repository="ajoe734/pantheon",
                head_sha=head,
                pr_number=777,
                head_branch="task/T-777",
                now=now,
            )
        )
        # Runs API error -> unknown (NEVER treated as no run!)
        err_state = auto_integrator.inspect_full_ci_dispatch_state(
            FakeJsonRunner([], query_error="HTTP 503 Service Unavailable"),
            repository="ajoe734/pantheon",
            binding=binding,
            now=now,
        )
        self.assertEqual(err_state.status, "unknown")
        self.assertIsNotNone(
            auto_integrator.outstanding_full_ci_dispatch_wait(
                FakeJsonRunner([], query_error="HTTP 503"),
                repository="ajoe734/pantheon",
                head_sha=head,
                pr_number=777,
                now=now,
            )
        )
        # Malformed payload -> unknown
        self.assertEqual(
            auto_integrator.inspect_full_ci_dispatch_state(
                FakeJsonRunner({"unexpected": True}),
                repository="ajoe734/pantheon",
                binding=binding,
                now=now,
            ).status,
            "unknown",
        )

    def test_integrate_task_dispatches_full_ci_instead_of_ci_red_and_retries_on_failure(self) -> None:
        candidate = auto_integrator.TaskCandidate(
            task_id="T-FULL-CI",
            title="Full CI dispatch",
            owner="Antigravity",
            reviewer="Codex",
            branch="task/T-FULL-CI",
        )
        pr = green_pr(number=777, task_id="T-FULL-CI")
        pr["url"] = "https://github.com/ajoe734/pantheon/pull/777"
        pr["mergeStateStatus"] = "BLOCKED"
        pr["statusCheckRollup"] = self._fast_only_rollup()
        gate = approved_gate(
            task_id="T-FULL-CI",
            pr_number=777,
            owner="Antigravity",
            reviewer="Codex",
        )
        cfg = {
            "review_gate": {"github_review_bridge_required": True, "github_review_identity": "shared"},
            "branch_workflow": {"task_pr": {"required_status_checks": list(self.REQUIRED)}},
        }
        bridge_mod = auto_integrator.github_review_bridge
        not_dispatched = bridge_mod.FullCiDispatchState(
            status=bridge_mod.FULL_CI_STATUS_NOT_DISPATCHED,
            detail="confirmed none",
            workflow_id="12345",
        )
        unknown_state = bridge_mod.FullCiDispatchState(
            status=bridge_mod.FULL_CI_STATUS_UNKNOWN,
            detail="HTTP 503",
            workflow_id="12345",
        )
        dispatched_state = bridge_mod.FullCiDispatchState(
            status=bridge_mod.FULL_CI_STATUS_DISPATCHED,
            detail="run 99 queued",
            workflow_id="12345",
            run_id=99,
        )

        # Confirmed not_dispatched -> POST once and wait.
        with (
            mock.patch.object(auto_integrator, "inspect_full_ci_dispatch_state", return_value=not_dispatched),
            mock.patch.object(auto_integrator, "open_unblock_task") as open_unblock,
            mock.patch.object(
                bridge_mod,
                "dispatch_branch_ci_if_needed",
                return_value=bridge_mod.FullCiDispatchOutcome(status="dispatched_now", dispatched=True),
            ) as dispatch_mock,
        ):
            result = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(),
                FakeRunner(pr=pr),
                execute=True,
                open_unblock=True,
                gate=gate,
                config=cfg,
            )
        self.assertEqual(result.action, "waiting")
        self.assertIn("checks are pending; not merging", result.detail)
        self.assertIn("dispatched Branch CI Gate", result.detail)
        dispatch_mock.assert_called_once()
        open_unblock.assert_not_called()

        # Unknown state (lookup failure) -> NEVER dispatch, stay waiting.
        with (
            mock.patch.object(auto_integrator, "inspect_full_ci_dispatch_state", return_value=unknown_state),
            mock.patch.object(auto_integrator, "open_unblock_task") as open_unblock,
            mock.patch.object(bridge_mod, "dispatch_branch_ci_if_needed") as dispatch_mock,
        ):
            unknown_result = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(),
                FakeRunner(pr=pr),
                execute=True,
                open_unblock=True,
                gate=gate,
                config=cfg,
            )
        self.assertEqual(unknown_result.action, "waiting")
        self.assertIn("unknown", unknown_result.detail)
        dispatch_mock.assert_not_called()
        open_unblock.assert_not_called()

        # Already dispatched -> NEVER re-dispatch, stay waiting.
        with (
            mock.patch.object(auto_integrator, "inspect_full_ci_dispatch_state", return_value=dispatched_state),
            mock.patch.object(auto_integrator, "open_unblock_task") as open_unblock,
            mock.patch.object(bridge_mod, "dispatch_branch_ci_if_needed") as dispatch_mock,
        ):
            wait_result = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(),
                FakeRunner(pr=pr),
                execute=True,
                open_unblock=True,
                gate=gate,
                config=cfg,
            )
        self.assertEqual(wait_result.action, "waiting")
        self.assertIn("not re-dispatching", wait_result.detail)
        dispatch_mock.assert_not_called()
        open_unblock.assert_not_called()

        # Dispatch failure stays waiting and surfaces the error for retry (never ci-red).
        with (
            mock.patch.object(auto_integrator, "inspect_full_ci_dispatch_state", return_value=not_dispatched),
            mock.patch.object(auto_integrator, "open_unblock_task") as open_unblock,
            mock.patch.object(
                bridge_mod,
                "dispatch_branch_ci_if_needed",
                side_effect=bridge_mod.GitHubReviewBridgeError("HTTP 502"),
            ),
        ):
            retry_result = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(),
                FakeRunner(pr=pr),
                execute=True,
                open_unblock=True,
                gate=gate,
                config=cfg,
            )
        self.assertEqual(retry_result.action, "waiting")
        self.assertIn("HTTP 502", retry_result.detail)
        open_unblock.assert_not_called()

    def test_integrate_candidate_does_not_redispatch_active_full_ci_at_or_beyond_90_minutes(
        self,
    ) -> None:
        from datetime import datetime, timedelta, timezone

        class _BranchCiAwareFakeRunner(FakeRunner):
            def __init__(
                self,
                *,
                pr: dict[str, Any],
                branch_ci_runs: list[dict[str, Any]] | None = None,
                branch_ci_dispatch_error: str = "",
            ) -> None:
                super().__init__(pr=pr)
                self.branch_ci_runs = list(branch_ci_runs or [])
                self.branch_ci_dispatches: list[dict[str, Any]] = []
                self.branch_ci_dispatch_error = branch_ci_dispatch_error

            def run(
                self,
                args: Sequence[str],
                *,
                cwd: Path = auto_integrator.ROOT,
                check: bool = True,
                env: Mapping[str, str] | None = None,
                timeout: float | None = None,
            ):
                command = [str(arg) for arg in args]
                joined = " ".join(command)
                if (
                    command[:2] == ["gh", "api"]
                    and len(command) == 3
                    and command[2].endswith("/actions/workflows?per_page=100")
                ):
                    self.commands.append(command)
                    return completed(
                        command,
                        stdout=auto_integrator.json.dumps(
                            {
                                "workflows": [
                                    {
                                        "id": 123,
                                        "name": "Canonical Review Gate",
                                        "state": "active",
                                    },
                                    {
                                        "id": 456,
                                        "name": "Branch CI Gate",
                                        "state": "active",
                                    },
                                ]
                            }
                        ),
                    )
                if (
                    command[:2] == ["gh", "api"]
                    and "/actions/workflows/456/runs" in joined
                    and "POST" not in command
                ):
                    self.commands.append(command)
                    return completed(
                        command,
                        stdout=auto_integrator.json.dumps(
                            {"workflow_runs": list(self.branch_ci_runs)}
                        ),
                    )
                if (
                    command[:2] == ["gh", "api"]
                    and "/actions/workflows/456/dispatches" in joined
                    and "POST" in command
                ):
                    self.commands.append(command)
                    api_payload: dict[str, Any] | None = None
                    if "--input" in command:
                        input_path = Path(command[command.index("--input") + 1])
                        api_payload = json.loads(input_path.read_text(encoding="utf-8"))
                        self.api_payloads.append(api_payload)
                    if self.branch_ci_dispatch_error:
                        raise auto_integrator.CommandFailure(
                            command, 1, self.branch_ci_dispatch_error
                        )
                    assert api_payload is not None
                    self.branch_ci_dispatches.append(dict(api_payload))
                    inputs = api_payload.get("inputs") or {}
                    self.branch_ci_runs.append(
                        {
                            "id": 9500 + len(self.branch_ci_dispatches),
                            "head_sha": inputs.get("expected_head_sha"),
                            "head_branch": api_payload.get("ref"),
                            "display_title": (
                                f"Branch CI Gate PR#{inputs.get('pr_number')} "
                                f"{inputs.get('expected_head_sha')}"
                            ),
                            "status": "queued",
                            "conclusion": None,
                            "created_at": datetime.now(timezone.utc)
                            .isoformat()
                            .replace("+00:00", "Z"),
                        }
                    )
                    return completed(command)
                return super().run(args, cwd=cwd, check=check, env=env, timeout=timeout)

        candidate = auto_integrator.TaskCandidate(
            task_id="T-FULL-CI-AGE",
            title="Full CI age dedup",
            owner="Antigravity",
            reviewer="Codex",
            branch="task/T-FULL-CI-AGE",
        )
        pr = green_pr(number=778, task_id="T-FULL-CI-AGE")
        pr["url"] = "https://github.com/ajoe734/pantheon/pull/778"
        pr["mergeStateStatus"] = "BLOCKED"
        pr["statusCheckRollup"] = self._fast_only_rollup()
        gate = approved_gate(
            task_id="T-FULL-CI-AGE",
            pr_number=778,
            owner="Antigravity",
            reviewer="Codex",
        )
        head_sha = str(pr["headRefOid"])
        cfg = {
            "review_gate": {
                "github_review_bridge_required": True,
                "github_review_identity": "shared",
            },
            "branch_workflow": {"task_pr": {"required_status_checks": list(self.REQUIRED)}},
        }

        def ts_minutes_ago(minutes: int) -> str:
            return (
                (datetime.now(timezone.utc) - timedelta(minutes=minutes))
                .isoformat()
                .replace("+00:00", "Z")
            )

        for status in ("queued", "pending", "in_progress"):
            for age_minutes in (90, 100, 170):
                with self.subTest(status=status, age_minutes=age_minutes):
                    runner = _BranchCiAwareFakeRunner(
                        pr=pr,
                        branch_ci_runs=[
                            {
                                "id": 9100 + age_minutes,
                                "head_sha": head_sha,
                                "head_branch": "task/T-FULL-CI-AGE",
                                "display_title": f"Branch CI Gate PR#778 {head_sha}",
                                "status": status,
                                "conclusion": None,
                                "created_at": ts_minutes_ago(age_minutes),
                            }
                        ],
                    )
                    with mock.patch.object(auto_integrator, "open_unblock_task") as open_unblock:
                        result = auto_integrator.integrate_candidate(
                            candidate,
                            auto_integrator.Settings(),
                            runner,
                            execute=True,
                            open_unblock=True,
                            gate=gate,
                            config=cfg,
                        )
                    self.assertEqual(result.action, "waiting")
                    self.assertIn("not re-dispatching", result.detail)
                    self.assertEqual(runner.branch_ci_dispatches, [])
                    open_unblock.assert_not_called()

        # Unconfirmed status at 120m fails closed to unknown without dispatching.
        unknown_runner = _BranchCiAwareFakeRunner(
            pr=pr,
            branch_ci_runs=[
                {
                    "id": 9200,
                    "head_sha": head_sha,
                    "head_branch": "task/T-FULL-CI-AGE",
                    "display_title": f"Branch CI Gate PR#778 {head_sha}",
                    "status": "",
                    "conclusion": None,
                    "created_at": ts_minutes_ago(120),
                }
            ],
        )
        with mock.patch.object(auto_integrator, "open_unblock_task") as open_unblock:
            unknown_result = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(),
                unknown_runner,
                execute=True,
                open_unblock=True,
                gate=gate,
                config=cfg,
            )
        self.assertEqual(unknown_result.action, "waiting")
        self.assertIn("unknown", unknown_result.detail)
        self.assertEqual(unknown_runner.branch_ci_dispatches, [])
        open_unblock.assert_not_called()

        # Genuine POST failure retries once after clearing; backdated active run (170m) never re-dispatches.
        retry_runner = _BranchCiAwareFakeRunner(
            pr=pr, branch_ci_dispatch_error="HTTP 503 Service Unavailable"
        )
        with mock.patch.object(auto_integrator, "open_unblock_task") as open_unblock:
            fail_result = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(),
                retry_runner,
                execute=True,
                open_unblock=True,
                gate=gate,
                config=cfg,
            )
            self.assertEqual(fail_result.action, "waiting")
            self.assertIn("HTTP 503", fail_result.detail)
            self.assertEqual(retry_runner.branch_ci_dispatches, [])

            retry_runner.branch_ci_dispatch_error = ""
            dispatch_result = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(),
                retry_runner,
                execute=True,
                open_unblock=True,
                gate=gate,
                config=cfg,
            )
            self.assertEqual(dispatch_result.action, "waiting")
            self.assertIn("dispatched Branch CI Gate", dispatch_result.detail)
            self.assertEqual(len(retry_runner.branch_ci_dispatches), 1)

            retry_runner.branch_ci_runs[0]["created_at"] = ts_minutes_ago(170)
            dedup_result = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(),
                retry_runner,
                execute=True,
                open_unblock=True,
                gate=gate,
                config=cfg,
            )
            self.assertEqual(dedup_result.action, "waiting")
            self.assertIn("not re-dispatching", dedup_result.detail)
            self.assertEqual(len(retry_runner.branch_ci_dispatches), 1)
            open_unblock.assert_not_called()

    def test_integrate_candidate_blocks_and_reopens_on_prepare_merge_workflow_drift_failure(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            status_root = Path(tmp_dir)
            candidate = auto_integrator.TaskCandidate(
                task_id="WF-DRIFT-001",
                title="Workflow drift check",
                owner="Codex",
                reviewer="Claude",
                branch="task/WF-DRIFT-001",
                raw_task={
                    "generation": 3,
                    "delivery_binding": {"pr": 99, "head_sha": APPROVED_HEAD},
                },
            )
            pr = green_pr(number=99, task_id="WF-DRIFT-001")
            pr["url"] = "https://github.com/ajoe734/pantheon/pull/99"
            pr["statusCheckRollup"] = [
                {"name": "Commit trailers", "conclusion": "SUCCESS"},
                {"name": "Runtime mirror guard", "conclusion": "SUCCESS"},
                {"name": "PR fast checks", "conclusion": "SUCCESS"},
                {
                    "name": auto_integrator.github_review_bridge.CANONICAL_REVIEW_CONTEXT,
                    "conclusion": "SUCCESS",
                },
                {"name": "Pin dispatch merge base", "conclusion": "FAILURE"},
                {"name": "Smoke acceptance", "conclusion": "SKIPPED"},
                {"name": "Service suites", "conclusion": "FAILURE"},
            ]
            runner = FakeRunner(pr=pr)
            cfg = {
                "review_gate": {
                    "github_review_bridge_required": True,
                    "github_review_identity": "shared",
                },
                "branch_workflow": {
                    "task_pr": {"required_status_checks": list(self.REQUIRED)}
                },
            }
            result = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(
                    status_identity_sha256="d" * 64,
                    command_runtime_sha="b" * 40,
                ),
                runner,
                status_root=status_root,
                execute=True,
                gate=approved_gate(
                    task_id="WF-DRIFT-001",
                    pr_number=99,
                    owner="Codex",
                    reviewer="Claude",
                ),
                config=cfg,
            )

            self.assertEqual(result.action, "blocked")
            self.assertIsNotNone(result.unblock_task_id)
            self.assertTrue(auto_integrator.unblock_contract.requires_source_reopen("ci-red"))
            self.assertEqual(runner.dispatches, [])
            self.assertFalse(
                any("actions/workflows" in " ".join(cmd) and "dispatches" in " ".join(cmd) for cmd in runner.commands)
            )
            self.assertFalse(
                any(cmd[:3] == ["gh", "pr", "merge"] for cmd in runner.commands)
            )
            self.assertIn("refresh", result.detail.lower())
            self.assertIn("re-handoff", result.detail.lower())

    def _pr777_fixture(self, *, task_id: str = "T-PRBOUND") -> tuple[auto_integrator.TaskCandidate, dict[str, Any], auto_integrator.ReviewGate, dict[str, Any]]:
        candidate = auto_integrator.TaskCandidate(
            task_id=task_id,
            title="PR-bound full CI verification",
            owner="Antigravity",
            reviewer="Codex",
            branch=f"task/{task_id}",
        )
        pr = green_pr(number=777, task_id=task_id)
        pr["url"] = "https://github.com/ajoe734/pantheon/pull/777"
        gate = approved_gate(
            task_id=task_id,
            pr_number=777,
            owner="Antigravity",
            reviewer="Codex",
        )
        cfg = {
            "review_gate": {
                "github_review_bridge_required": True,
                "github_review_identity": "shared",
            },
            "branch_workflow": {
                "task_pr": {"required_status_checks": list(self.REQUIRED)}
            },
        }
        return candidate, pr, gate, cfg

    def test_cross_pr_same_sha_rollup_never_skips_inspect_or_merges_unverified_pr(
        self,
    ) -> None:
        from datetime import datetime, timedelta, timezone

        ts = lambda age_m: (
            (datetime.now(timezone.utc) - timedelta(minutes=age_m))
            .isoformat()
            .replace("+00:00", "Z")
        )
        candidate, base_pr, gate, cfg = self._pr777_fixture()
        other_pr_run = {
            "id": 88801,
            "event": "workflow_dispatch",
            "head_sha": APPROVED_HEAD,
            "head_branch": "task/OTHER-888",
            "display_title": f"Branch CI Gate PR#888 {APPROVED_HEAD}",
            "status": "completed",
            "conclusion": "success",
            "created_at": ts(40),
            "updated_at": ts(20),
        }
        pin_check = {
            "__typename": "CheckRun",
            "name": "Pin dispatch merge base",
            "workflowName": "Branch CI Gate",
            "status": "COMPLETED",
            "conclusion": "SUCCESS",
            "isRequired": False,
        }
        smoke_check = {
            "__typename": "CheckRun",
            "name": "Smoke acceptance",
            "workflowName": "Branch CI Gate",
            "status": "COMPLETED",
            "conclusion": "SUCCESS",
            "isRequired": True,
        }
        suites_check = {
            "__typename": "CheckRun",
            "name": "Service suites",
            "workflowName": "Branch CI Gate",
            "status": "COMPLETED",
            "conclusion": "SUCCESS",
            "isRequired": True,
        }
        cases = (
            ("fast_only_blocked", "BLOCKED", self._fast_only_rollup()),
            ("other_pr_pin_success_blocked", "BLOCKED", self._fast_only_rollup() + [pin_check]),
            ("other_pr_all_green_clean", "CLEAN", self._fast_only_rollup() + [pin_check, smoke_check, suites_check]),
        )
        real_inspect = auto_integrator.inspect_full_ci_dispatch_state
        for label, merge_state, rollup in cases:
            with self.subTest(case=label, execute=False):
                pr = {**base_pr, "mergeStateStatus": merge_state, "statusCheckRollup": rollup}
                runner = FakeRunner(pr=pr, branch_ci_runs=[other_pr_run])
                with mock.patch.object(
                    auto_integrator, "inspect_full_ci_dispatch_state", wraps=real_inspect
                ) as inspect_spy:
                    result = auto_integrator.integrate_candidate(
                        candidate,
                        auto_integrator.Settings(),
                        runner,
                        execute=False,
                        gate=gate,
                        config=cfg,
                    )
                self.assertGreaterEqual(inspect_spy.call_count, 1)
                self.assertEqual(result.action, "waiting")
                self.assertIn("would dispatch Branch CI Gate", result.detail)
                self.assertFalse(
                    any(cmd[:4] == ["gh", "api", "--method", "PUT"] and "/merge" in " ".join(cmd) for cmd in runner.commands)
                )

            with self.subTest(case=label, execute=True):
                pr = {**base_pr, "mergeStateStatus": merge_state, "statusCheckRollup": rollup}
                runner = FakeRunner(
                    pr=pr,
                    branch_ci_runs=[other_pr_run],
                    branch_ci_dispatch_error="HTTP 503 Service Unavailable",
                )
                with mock.patch.object(
                    auto_integrator, "inspect_full_ci_dispatch_state", wraps=real_inspect
                ) as inspect_spy:
                    fail_result = auto_integrator.integrate_candidate(
                        candidate,
                        auto_integrator.Settings(),
                        runner,
                        execute=True,
                        gate=gate,
                        config=cfg,
                    )
                self.assertGreaterEqual(inspect_spy.call_count, 1)
                self.assertEqual(fail_result.action, "waiting")
                self.assertIn("HTTP 503", fail_result.detail)
                self.assertEqual(runner.branch_ci_dispatches, [])

                runner.branch_ci_dispatch_error = ""
                dispatch_result = auto_integrator.integrate_candidate(
                    candidate,
                    auto_integrator.Settings(),
                    runner,
                    execute=True,
                    gate=gate,
                    config=cfg,
                )
                self.assertEqual(dispatch_result.action, "waiting")
                self.assertIn("dispatched Branch CI Gate", dispatch_result.detail)
                self.assertEqual(len(runner.branch_ci_dispatches), 1)
                self.assertEqual(runner.branch_ci_dispatches[0]["inputs"]["pr_number"], "777")
                self.assertFalse(
                    any(cmd[:4] == ["gh", "api", "--method", "PUT"] and "/merge" in " ".join(cmd) for cmd in runner.commands)
                )

        # While #777 run is queued or lookup is unknown, green+CLEAN rollup still waits without merging.
        green_clean_pr = {
            **base_pr,
            "mergeStateStatus": "CLEAN",
            "statusCheckRollup": self._fast_only_rollup() + [pin_check, smoke_check, suites_check],
        }
        active_runner = FakeRunner(
            pr=green_clean_pr,
            branch_ci_runs=[
                other_pr_run,
                {
                    "id": 77701,
                    "event": "workflow_dispatch",
                    "head_sha": APPROVED_HEAD,
                    "head_branch": "task/T-PRBOUND",
                    "display_title": f"Branch CI Gate PR#777 {APPROVED_HEAD}",
                    "status": "in_progress",
                    "conclusion": None,
                    "created_at": ts(5),
                },
            ],
        )
        active_res = auto_integrator.integrate_candidate(
            candidate, auto_integrator.Settings(), active_runner, execute=True, gate=gate, config=cfg
        )
        self.assertEqual(active_res.action, "waiting")
        self.assertIn("not re-dispatching", active_res.detail)
        self.assertEqual(active_runner.branch_ci_dispatches, [])

        unknown_runner = FakeRunner(
            pr=green_clean_pr,
            branch_ci_runs=[other_pr_run],
            branch_ci_runs_query_error="HTTP 502 Bad Gateway",
        )
        unknown_res = auto_integrator.integrate_candidate(
            candidate, auto_integrator.Settings(), unknown_runner, execute=True, gate=gate, config=cfg
        )
        self.assertEqual(unknown_res.action, "waiting")
        self.assertIn("unknown", unknown_res.detail)
        self.assertEqual(unknown_runner.branch_ci_dispatches, [])

        # Once #777's own run succeeds, it merges cleanly with 0 new dispatches (manual success dedup too).
        succeeded_runner = FakeRunner(
            pr=green_clean_pr,
            branch_ci_runs=[
                other_pr_run,
                *self._bound_runs(
                    {
                        "id": 77702,
                        "event": "workflow_dispatch",
                        "head_sha": APPROVED_HEAD,
                        "head_branch": "task/T-PRBOUND",
                        "display_title": f"Branch CI Gate PR#777 {APPROVED_HEAD}",
                        "status": "completed",
                        "conclusion": "success",
                        "created_at": ts(15),
                        "updated_at": ts(2),
                    }
                ),
            ],
            branch_ci_jobs=self._green_jobs(77702),
        )
        ok_res = auto_integrator.integrate_candidate(
            candidate, auto_integrator.Settings(), succeeded_runner, execute=False, gate=gate, config=cfg
        )
        self.assertEqual(ok_res.action, "would_merge")
        self.assertEqual(succeeded_runner.branch_ci_dispatches, [])

    def test_run_omitted_once_by_workflow_view_is_not_redispatched(self) -> None:
        candidate, base_pr, gate, cfg = self._pr777_fixture(task_id="T-OMITTED-ONCE")
        pr = {**base_pr, "statusCheckRollup": self._fast_only_rollup()}
        active = {
            "id": 52571193334,
            "event": "workflow_dispatch",
            "head_sha": APPROVED_HEAD,
            "head_branch": "task/T-OMITTED-ONCE",
            "display_title": f"Branch CI Gate PR#777 {APPROVED_HEAD}",
            "status": "in_progress",
            "conclusion": None,
        }

        class OmittingRunner(FakeRunner):
            def run(self, args, **kwargs):  # type: ignore[override]
                if "/actions/runs?" in str(args[-1]):
                    self.commands.append([str(arg) for arg in args])
                    return completed(args, stdout=json.dumps({"workflow_runs": [active]}))
                return super().run(args, **kwargs)

        runner = OmittingRunner(pr=pr)
        result = auto_integrator.integrate_candidate(
            candidate, auto_integrator.Settings(), runner, execute=True, gate=gate, config=cfg
        )
        self.assertEqual(result.action, "waiting", result.detail)
        self.assertIn("not re-dispatching full Branch CI", result.detail)
        self.assertIn("52571193334", result.detail)
        self.assertEqual(runner.branch_ci_dispatches, [])

    def test_untitled_workflow_view_run_not_resolved_by_id_is_not_redispatched(self) -> None:
        candidate, base_pr, gate, cfg = self._pr777_fixture(task_id="T-UNTITLED-ONCE")
        pr = {**base_pr, "statusCheckRollup": self._fast_only_rollup()}
        untitled = {
            "id": 52571193334,
            "event": "workflow_dispatch",
            "head_sha": APPROVED_HEAD,
            "head_branch": "task/T-UNTITLED-ONCE",
            "display_title": "Branch CI Gate",
            "status": "queued",
            "conclusion": None,
        }

        class UntitledRunner(FakeRunner):
            def run(self, args, **kwargs):  # type: ignore[override]
                endpoint = str(args[-1])
                for view, runs in (("/actions/workflows/456/runs", [untitled]), ("/actions/runs?", [])):
                    if view in endpoint:
                        self.commands.append([str(arg) for arg in args])
                        return completed(args, stdout=json.dumps({"workflow_runs": runs}))
                return super().run(args, **kwargs)

        runner = UntitledRunner(pr=pr)
        result = auto_integrator.integrate_candidate(
            candidate, auto_integrator.Settings(), runner, execute=True, gate=gate, config=cfg
        )
        self.assertIn("52571193334", result.detail)
        self.assertNotEqual(result.action, "merged", result.detail)
        self.assertEqual(runner.branch_ci_dispatches, [])

    def test_same_sha_push_and_missing_pr_number_dispatch_never_satisfy_pr_gate(
        self,
    ) -> None:
        from datetime import datetime, timedelta, timezone

        ts = lambda age_m: (
            (datetime.now(timezone.utc) - timedelta(minutes=age_m))
            .isoformat()
            .replace("+00:00", "Z")
        )
        candidate, base_pr, gate, cfg = self._pr777_fixture(task_id="T-PUSH-COLLISION")
        pr = {
            **base_pr,
            "mergeStateStatus": "CLEAN",
            "statusCheckRollup": self._fast_only_rollup()
            + [
                {"__typename": "CheckRun", "name": "Pin dispatch merge base", "workflowName": "Branch CI Gate", "status": "COMPLETED", "conclusion": "SUCCESS", "isRequired": False},
                {"__typename": "CheckRun", "name": "Smoke acceptance", "workflowName": "Branch CI Gate", "status": "COMPLETED", "conclusion": "SUCCESS", "isRequired": True},
                {"__typename": "CheckRun", "name": "Service suites", "workflowName": "Branch CI Gate", "status": "COMPLETED", "conclusion": "SUCCESS", "isRequired": True},
            ],
        }
        for label, bad_run in (
            (
                "same_sha_push_run",
                {
                    "id": 55501,
                    "event": "push",
                    "head_sha": APPROVED_HEAD,
                    "head_branch": "task/T-PUSH-COLLISION",
                    "display_title": "Branch CI Gate",
                    "status": "completed",
                    "conclusion": "success",
                    "created_at": ts(25),
                    "updated_at": ts(10),
                },
            ),
            (
                "dispatch_without_pr_number",
                {
                    "id": 55502,
                    "event": "workflow_dispatch",
                    "head_sha": APPROVED_HEAD,
                    "head_branch": "task/T-PUSH-COLLISION",
                    "display_title": f"Branch CI Gate {APPROVED_HEAD}",
                    "status": "completed",
                    "conclusion": "success",
                    "created_at": ts(25),
                    "updated_at": ts(10),
                },
            ),
        ):
            with self.subTest(case=label):
                runner = FakeRunner(pr=pr, branch_ci_runs=[bad_run])
                result = auto_integrator.integrate_candidate(
                    candidate,
                    auto_integrator.Settings(),
                    runner,
                    execute=True,
                    gate=gate,
                    config=cfg,
                )
                self.assertEqual(result.action, "waiting")
                self.assertIn("dispatched Branch CI Gate", result.detail)
                self.assertEqual(len(runner.branch_ci_dispatches), 1)
                self.assertEqual(runner.branch_ci_dispatches[0]["inputs"]["pr_number"], "777")
                self.assertFalse(
                    any(cmd[:4] == ["gh", "api", "--method", "PUT"] and "/merge" in " ".join(cmd) for cmd in runner.commands)
                )

    def test_masked_pr_full_ci_failure_blocks_ci_red_even_with_green_rollup(
        self,
    ) -> None:
        from datetime import datetime, timedelta, timezone

        ts = lambda age_m: (
            (datetime.now(timezone.utc) - timedelta(minutes=age_m))
            .isoformat()
            .replace("+00:00", "Z")
        )
        candidate, base_pr, gate, cfg = self._pr777_fixture(task_id="T-MASKED-FAIL")
        pr = {
            **base_pr,
            "mergeStateStatus": "CLEAN",
            "statusCheckRollup": self._fast_only_rollup()
            + [
                {"__typename": "CheckRun", "name": "Smoke acceptance", "workflowName": "Branch CI Gate", "status": "COMPLETED", "conclusion": "SUCCESS", "isRequired": True},
                {"__typename": "CheckRun", "name": "Service suites", "workflowName": "Branch CI Gate", "status": "COMPLETED", "conclusion": "SUCCESS", "isRequired": True},
            ],
        }
        other_pr_success = {
            "id": 88899,
            "event": "workflow_dispatch",
            "head_sha": APPROVED_HEAD,
            "head_branch": "task/OTHER-888",
            "display_title": f"Branch CI Gate PR#888 {APPROVED_HEAD}",
            "status": "completed",
            "conclusion": "success",
            "created_at": ts(40),
            "updated_at": ts(30),
        }
        for age_m in (2, 20):
            with self.subTest(failure_age_minutes=age_m):
                own_failure = {
                    "id": 77799,
                    "event": "workflow_dispatch",
                    "head_sha": APPROVED_HEAD,
                    "head_branch": "task/T-MASKED-FAIL",
                    "display_title": f"Branch CI Gate PR#777 {APPROVED_HEAD}",
                    "status": "completed",
                    "conclusion": "failure",
                    "created_at": ts(age_m + 5),
                    "updated_at": ts(age_m),
                }
                runner = FakeRunner(
                    pr=pr,
                    branch_ci_runs=self._bound_runs(other_pr_success, own_failure),
                    branch_ci_jobs=self._failed_shard_jobs(77799),
                )
                with mock.patch.object(auto_integrator, "open_unblock_task") as open_unblock:
                    result = auto_integrator.integrate_candidate(
                        candidate,
                        auto_integrator.Settings(),
                        runner,
                        execute=True,
                        open_unblock=True,
                        gate=gate,
                        config=cfg,
                    )
                self.assertEqual(result.action, "blocked")
                self.assertIn("failed", result.detail)
                self.assertEqual(runner.branch_ci_dispatches, [])
                open_unblock.assert_called_once()
                self.assertEqual(open_unblock.call_args.args[1], "ci-red")

    def test_revalidate_before_merge_requires_succeeded_pr_bound_full_ci_run(
        self,
    ) -> None:
        from datetime import datetime, timedelta, timezone

        ts = lambda age_m: (
            (datetime.now(timezone.utc) - timedelta(minutes=age_m))
            .isoformat()
            .replace("+00:00", "Z")
        )
        candidate, base_pr, gate, cfg = self._pr777_fixture(task_id="T-FINAL-REVAL")
        pr = {
            **base_pr,
            "mergeStateStatus": "CLEAN",
            "statusCheckRollup": self._fast_only_rollup()
            + [
                {"__typename": "CheckRun", "name": "Smoke acceptance", "workflowName": "Branch CI Gate", "status": "COMPLETED", "conclusion": "SUCCESS", "isRequired": True},
                {"__typename": "CheckRun", "name": "Service suites", "workflowName": "Branch CI Gate", "status": "COMPLETED", "conclusion": "SUCCESS", "isRequired": True},
            ],
        }
        prior_decision = gate.decide(candidate, pr, auto_integrator.Settings())
        other_pr_run = {
            "id": 88810,
            "event": "workflow_dispatch",
            "head_sha": APPROVED_HEAD,
            "head_branch": "task/OTHER-888",
            "display_title": f"Branch CI Gate PR#888 {APPROVED_HEAD}",
            "status": "completed",
            "conclusion": "success",
            "created_at": ts(40),
            "updated_at": ts(20),
        }
        push_run = {
            "id": 88811,
            "event": "push",
            "head_sha": APPROVED_HEAD,
            "head_branch": "task/T-FINAL-REVAL",
            "display_title": "Branch CI Gate",
            "status": "completed",
            "conclusion": "success",
            "created_at": ts(40),
            "updated_at": ts(20),
        }
        own_active = {
            "id": 77710,
            "event": "workflow_dispatch",
            "head_sha": APPROVED_HEAD,
            "head_branch": "task/T-FINAL-REVAL",
            "display_title": f"Branch CI Gate PR#777 {APPROVED_HEAD}",
            "status": "in_progress",
            "conclusion": None,
            "created_at": ts(5),
        }
        own_failure = {
            "id": 77711,
            "event": "workflow_dispatch",
            "head_sha": APPROVED_HEAD,
            "head_branch": "task/T-FINAL-REVAL",
            "display_title": f"Branch CI Gate PR#777 {APPROVED_HEAD}",
            "status": "completed",
            "conclusion": "failure",
            "created_at": ts(15),
            "updated_at": ts(5),
        }
        own_success = {
            "id": 77712,
            "event": "workflow_dispatch",
            "head_sha": APPROVED_HEAD,
            "head_branch": "task/T-FINAL-REVAL",
            "display_title": f"Branch CI Gate PR#777 {APPROVED_HEAD}",
            "status": "completed",
            "conclusion": "success",
            "created_at": ts(15),
            "updated_at": ts(2),
        }

        for label, runs, query_error, expected_reason, expected_waiting in (
            ("other_pr_only", [other_pr_run], "", "final-ci-not-green", True),
            ("push_only", [push_run], "", "final-ci-not-green", True),
            ("own_active", [other_pr_run, own_active], "", "final-ci-not-green", True),
            ("lookup_error", [other_pr_run], "HTTP 503", "final-ci-not-green", True),
            ("own_failure_masked", [other_pr_run, own_failure], "", "final-ci-red", False),
        ):
            with self.subTest(case=label):
                runner = FakeRunner(
                    pr=pr,
                    branch_ci_runs=self._bound_runs(*runs)
                    if label == "own_failure_masked"
                    else runs,
                    branch_ci_runs_query_error=query_error,
                    branch_ci_jobs=self._failed_shard_jobs(77711)
                    if label == "own_failure_masked"
                    else None,
                )
                with self.assertRaises(auto_integrator.FinalMergeRevalidationError) as ctx:
                    auto_integrator.revalidate_before_merge(
                        candidate,
                        auto_integrator.Settings(),
                        runner,
                        root=REPO_ROOT,
                        status_root=REPO_ROOT,
                        canonical_state_file=None,
                        prior_gate=gate,
                        prior_decision=prior_decision,
                        prior_pr_number=777,
                        config=cfg,
                    )
                self.assertEqual(ctx.exception.reason, expected_reason)
                self.assertEqual(ctx.exception.waiting, expected_waiting)
                self.assertEqual(runner.branch_ci_dispatches, [])

        # Positive control: own PR+head succeeded run passes final revalidation.
        own_success = self._bound_runs(own_success)[0]
        green_jobs = self._green_jobs(own_success["id"])
        ok_runner = FakeRunner(
            pr=pr,
            branch_ci_runs=[other_pr_run, own_success],
            branch_ci_jobs=green_jobs,
        )
        _, _, fresh_checks = auto_integrator.revalidate_before_merge(
            candidate,
            auto_integrator.Settings(),
            ok_runner,
            root=REPO_ROOT,
            status_root=REPO_ROOT,
            canonical_state_file=None,
            prior_gate=gate,
            prior_decision=prior_decision,
            prior_pr_number=777,
            config=cfg,
        )
        self.assertEqual(fresh_checks.state, "green")

        # End-to-end race: #777 run regresses to in_progress between pre-check and final lock -> waiting, 0 merges.
        race_runner = FakeRunner(
            pr=pr,
            branch_ci_runs=[other_pr_run, own_success],
            branch_ci_jobs=green_jobs,
        )
        real_inspect = auto_integrator.inspect_full_ci_dispatch_state
        call_count = {"n": 0}

        def flip_on_second_call(*args: Any, **kwargs: Any):
            call_count["n"] += 1
            if call_count["n"] == 2:
                return auto_integrator.github_review_bridge.FullCiDispatchState(
                    status=auto_integrator.github_review_bridge.FULL_CI_STATUS_DISPATCHED,
                    detail="dispatched full CI run 77713 is in_progress",
                    workflow_id="456",
                    run_id=77713,
                    run_status="in_progress",
                )
            return real_inspect(*args, **kwargs)

        with mock.patch.object(
            auto_integrator, "inspect_full_ci_dispatch_state", side_effect=flip_on_second_call
        ):
            race_res = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(),
                race_runner,
                execute=True,
                gate=gate,
                config=cfg,
            )
        self.assertEqual(race_res.action, "waiting")
        self.assertEqual(call_count["n"], 2)
        self.assertFalse(
            any(cmd[:4] == ["gh", "api", "--method", "PUT"] and "/merge" in " ".join(cmd) for cmd in race_runner.commands)
        )

    def test_incompatible_legacy_branch_ci_422_blocks_ci_red_and_is_idempotent(
        self,
    ) -> None:
        from datetime import datetime, timedelta, timezone

        ts = lambda age_m: (
            (datetime.now(timezone.utc) - timedelta(minutes=age_m))
            .isoformat()
            .replace("+00:00", "Z")
        )
        candidate, base_pr, gate, cfg = self._pr777_fixture(task_id="T-LEGACY-422")
        pr = {
            **base_pr,
            "mergeStateStatus": "CLEAN",
            "statusCheckRollup": self._fast_only_rollup()
            + [
                {"__typename": "CheckRun", "name": "Smoke acceptance", "workflowName": "Branch CI Gate", "status": "COMPLETED", "conclusion": "SUCCESS", "isRequired": True},
                {"__typename": "CheckRun", "name": "Service suites", "workflowName": "Branch CI Gate", "status": "COMPLETED", "conclusion": "SUCCESS", "isRequired": True},
            ],
        }
        incompatible_errors = [
            'gh: Unexpected inputs provided: ["pr_number", "base_ref"] (HTTP 422)',
            "gh: Required input 'promote_pr_number' not provided (HTTP 422)",
            "gh: Workflow does not have 'workflow_dispatch' trigger (HTTP 422)",
        ]
        for err_msg in incompatible_errors:
            with self.subTest(error=err_msg):
                runner = FakeRunner(
                    pr=pr,
                    branch_ci_runs=[],
                    branch_ci_dispatch_error=err_msg,
                )
                with mock.patch.object(auto_integrator, "open_unblock_task") as open_unblock:
                    open_unblock.return_value = "INTEGRATION-UNBLOCK-TEST"
                    result = auto_integrator.integrate_candidate(
                        candidate,
                        auto_integrator.Settings(),
                        runner,
                        execute=True,
                        open_unblock=True,
                        gate=gate,
                        config=cfg,
                    )
                self.assertEqual(result.action, "blocked")
                self.assertEqual(result.unblock_task_id, "INTEGRATION-UNBLOCK-TEST")
                self.assertIn("refresh", result.detail.lower())
                self.assertIn("re-handoff", result.detail.lower())
                open_unblock.assert_called_once()
                self.assertEqual(open_unblock.call_args.args[1], "ci-red")
                self.assertFalse(
                    any(cmd[:4] == ["gh", "api", "--method", "PUT"] and "/merge" in " ".join(cmd) for cmd in runner.commands)
                )

        # End-to-end durable unblock request idempotency (no random temp filename in detail).
        idempotent_candidate = auto_integrator.TaskCandidate(
            task_id=candidate.task_id,
            title=candidate.title,
            owner=candidate.owner,
            reviewer=candidate.reviewer,
            branch=candidate.branch,
            repository_slug="ajoe734/pantheon",
            raw_task={
                "generation": 1,
                "delivery_binding": {"pr": 777, "head_sha": APPROVED_HEAD},
            },
        )
        with tempfile.TemporaryDirectory() as tmp:
            status_root = Path(tmp)
            settings = auto_integrator.Settings(
                command_runtime_sha="b" * 40,
                status_identity_sha256="c" * 64,
            )
            r1 = FakeRunner(
                pr=pr,
                branch_ci_runs=[],
                branch_ci_dispatch_error='gh: Unexpected inputs provided: ["pr_number", "base_ref"] (HTTP 422)',
            )
            r2 = FakeRunner(
                pr=pr,
                branch_ci_runs=[],
                branch_ci_dispatch_error='gh: Unexpected inputs provided: ["pr_number", "base_ref"] (HTTP 422)',
            )
            res1 = auto_integrator.integrate_candidate(
                idempotent_candidate, settings, r1, status_root=status_root, execute=True, open_unblock=True, gate=gate, config=cfg
            )
            res2 = auto_integrator.integrate_candidate(
                idempotent_candidate, settings, r2, status_root=status_root, execute=True, open_unblock=True, gate=gate, config=cfg
            )
            self.assertEqual(res1.action, "blocked")
            self.assertEqual(res2.action, "blocked")
            self.assertEqual(res1.detail, res2.detail)
            self.assertEqual(res1.unblock_task_id, res2.unblock_task_id)
            self.assertTrue(auto_integrator.unblock_contract.requires_source_reopen("ci-red"))
            inbox_files = sorted((status_root / auto_integrator.UNBLOCK_REQUEST_INBOX).glob("*.json"))
            self.assertEqual(len(inbox_files), 1)
            payload = json.loads(inbox_files[0].read_text(encoding="utf-8"))
            self.assertEqual(payload["reason"], "ci-red")

        # Transient errors remain waiting and retry cleanly.
        for transient_err in (
            "HTTP 503 Service Unavailable",
            "HTTP 429 API rate limit exceeded",
            "gh: No ref found for: task/T-LEGACY-422 (HTTP 422)",
        ):
            with self.subTest(transient=transient_err):
                t_runner = FakeRunner(
                    pr=pr,
                    branch_ci_runs=[],
                    branch_ci_dispatch_error=transient_err,
                )
                with mock.patch.object(auto_integrator, "open_unblock_task") as open_unblock:
                    t_res = auto_integrator.integrate_candidate(
                        candidate, auto_integrator.Settings(), t_runner, execute=True, open_unblock=True, gate=gate, config=cfg
                    )
                self.assertEqual(t_res.action, "waiting")
                open_unblock.assert_not_called()
                t_runner.branch_ci_dispatch_error = ""
                retry_res = auto_integrator.integrate_candidate(
                    candidate, auto_integrator.Settings(), t_runner, execute=True, open_unblock=True, gate=gate, config=cfg
                )
                self.assertEqual(retry_res.action, "waiting")
                self.assertIn("dispatched Branch CI Gate", retry_res.detail)

        # BEHIND PR whose head supports the new workflow dispatches normally and waits.
        behind_pr = {**pr, "mergeStateStatus": "BEHIND"}
        behind_runner = FakeRunner(pr=behind_pr, branch_ci_runs=[])
        behind_res = auto_integrator.integrate_candidate(
            candidate, auto_integrator.Settings(), behind_runner, execute=True, gate=gate, config=cfg
        )
        self.assertEqual(behind_res.action, "waiting")
        self.assertEqual(len(behind_runner.branch_ci_dispatches), 1)
        self.assertIn("dispatched Branch CI Gate", behind_res.detail)

        # Active PR-bound run waits without re-dispatching.
        active_runner = FakeRunner(
            pr=pr,
            branch_ci_runs=[
                {
                    "id": 77750,
                    "event": "workflow_dispatch",
                    "head_sha": APPROVED_HEAD,
                    "head_branch": "task/T-LEGACY-422",
                    "display_title": f"Branch CI Gate PR#777 {APPROVED_HEAD}",
                    "status": "in_progress",
                    "conclusion": None,
                    "created_at": ts(5),
                }
            ],
        )
        active_res = auto_integrator.integrate_candidate(
            candidate, auto_integrator.Settings(), active_runner, execute=True, gate=gate, config=cfg
        )
        self.assertEqual(active_res.action, "waiting")
        self.assertEqual(active_runner.branch_ci_dispatches, [])

    def test_truncated_and_paginated_branch_ci_runs_block_or_wait_across_both_gates(
        self,
    ) -> None:
        from datetime import datetime, timedelta, timezone

        ts = lambda age_m: (
            (datetime.now(timezone.utc) - timedelta(minutes=age_m))
            .isoformat()
            .replace("+00:00", "Z")
        )
        candidate, base_pr, gate, cfg = self._pr777_fixture(task_id="T-PAGING")
        pr = {
            **base_pr,
            "mergeStateStatus": "CLEAN",
            "statusCheckRollup": self._fast_only_rollup()
            + [
                {"__typename": "CheckRun", "name": "Smoke acceptance", "workflowName": "Branch CI Gate", "status": "COMPLETED", "conclusion": "SUCCESS", "isRequired": True},
                {"__typename": "CheckRun", "name": "Service suites", "workflowName": "Branch CI Gate", "status": "COMPLETED", "conclusion": "SUCCESS", "isRequired": True},
            ],
        }
        prior_decision = gate.decide(candidate, pr, auto_integrator.Settings())
        hundred_successes = [
            {
                "id": i,
                "event": "workflow_dispatch",
                "head_sha": APPROVED_HEAD,
                "head_branch": "task/T-PAGING",
                "display_title": f"Branch CI Gate PR#777 {APPROVED_HEAD}",
                "status": "completed",
                "conclusion": "success",
                "created_at": ts(300 - i),
                "updated_at": ts(200 - i),
            }
            for i in range(1, 101)
        ]
        newer_failure = {
            "id": 101,
            "event": "workflow_dispatch",
            "head_sha": APPROVED_HEAD,
            "head_branch": "task/T-PAGING",
            "display_title": f"Branch CI Gate PR#777 {APPROVED_HEAD}",
            "status": "completed",
            "conclusion": "failure",
            "created_at": ts(5),
            "updated_at": ts(1),
        }

        # Paginated full scan finds the 101st failing run -> ci-red / final-ci-red.
        paged_runner = FakeRunner(
            pr=pr,
            branch_ci_runs=self._bound_runs(*hundred_successes, newer_failure),
            branch_ci_jobs=self._failed_shard_jobs(101),
            branch_ci_runs_total_count=101,
            branch_ci_runs_paginate=True,
        )
        with mock.patch.object(auto_integrator, "open_unblock_task") as open_unblock:
            paged_res = auto_integrator.integrate_candidate(
                candidate, auto_integrator.Settings(), paged_runner, execute=True, open_unblock=True, gate=gate, config=cfg
            )
        self.assertEqual(paged_res.action, "blocked")
        self.assertEqual(paged_runner.branch_ci_dispatches, [])
        open_unblock.assert_called_once()
        self.assertEqual(open_unblock.call_args.args[1], "ci-red")

        with self.assertRaises(auto_integrator.FinalMergeRevalidationError) as ctx:
            auto_integrator.revalidate_before_merge(
                candidate,
                auto_integrator.Settings(),
                paged_runner,
                root=REPO_ROOT,
                status_root=REPO_ROOT,
                canonical_state_file=None,
                prior_gate=gate,
                prior_decision=prior_decision,
                prior_pr_number=777,
                config=cfg,
            )
        self.assertEqual(ctx.exception.reason, "final-ci-red")
        self.assertFalse(ctx.exception.waiting)

        # Truncated runs (page-unaware 100 successes, or page 2 HTTP 502) -> unknown waiting / final-ci-not-green.
        for label, runner_kwargs in (
            (
                "page_unaware_100",
                {
                    "branch_ci_runs": hundred_successes,
                    "branch_ci_runs_total_count": 101,
                    "branch_ci_runs_paginate": False,
                },
            ),
            (
                "page2_http_502",
                {
                    "branch_ci_runs": hundred_successes + [newer_failure],
                    "branch_ci_runs_total_count": 101,
                    "branch_ci_runs_paginate": True,
                    "branch_ci_runs_page_errors": {2: "HTTP 502 Bad Gateway"},
                },
            ),
        ):
            with self.subTest(truncated=label):
                trunc_runner = FakeRunner(pr=pr, **runner_kwargs)
                trunc_res = auto_integrator.integrate_candidate(
                    candidate, auto_integrator.Settings(), trunc_runner, execute=True, gate=gate, config=cfg
                )
                self.assertEqual(trunc_res.action, "waiting")
                self.assertIn("unknown", trunc_res.detail)
                self.assertEqual(trunc_runner.branch_ci_dispatches, [])
                self.assertFalse(
                    any(cmd[:4] == ["gh", "api", "--method", "PUT"] and "/merge" in " ".join(cmd) for cmd in trunc_runner.commands)
                )
                with self.assertRaises(auto_integrator.FinalMergeRevalidationError) as ctx:
                    auto_integrator.revalidate_before_merge(
                        candidate,
                        auto_integrator.Settings(),
                        trunc_runner,
                        root=REPO_ROOT,
                        status_root=REPO_ROOT,
                        canonical_state_file=None,
                        prior_gate=gate,
                        prior_decision=prior_decision,
                        prior_pr_number=777,
                        config=cfg,
                    )
                self.assertEqual(ctx.exception.reason, "final-ci-not-green")
                self.assertTrue(ctx.exception.waiting)

    def test_persona_owner_contract_waiting_failure_drift_and_repush(self) -> None:
        from datetime import datetime, timedelta, timezone

        ts = lambda age_m: (
            (datetime.now(timezone.utc) - timedelta(minutes=age_m))
            .isoformat()
            .replace("+00:00", "Z")
        )
        candidate, base_pr, gate, cfg = self._pr777_fixture(task_id="T-POC-GATE")

        # 1. Active Persona Owner Contract check (queued / in_progress) waits without ci-red.
        for state in ("QUEUED", "IN_PROGRESS"):
            with self.subTest(waiting_state=state):
                pr_waiting = {
                    **base_pr,
                    "statusCheckRollup": self._fast_only_rollup()
                    + [
                        {
                            "__typename": "CheckRun",
                            "name": "Persona Owner Contract / Persona provisioning owner contracts",
                            "workflowName": "Branch CI Gate",
                            "status": state,
                            "conclusion": None,
                            "isRequired": False,
                        }
                    ],
                }
                self.assertTrue(auto_integrator.has_full_ci_check_in_rollup(pr_waiting["statusCheckRollup"]))
                runner = FakeRunner(
                    pr=pr_waiting,
                    branch_ci_runs=[
                        {
                            "id": 77760,
                            "event": "workflow_dispatch",
                            "head_sha": APPROVED_HEAD,
                            "head_branch": "task/T-POC-GATE",
                            "display_title": f"Branch CI Gate PR#777 {APPROVED_HEAD}",
                            "status": "in_progress",
                            "conclusion": None,
                            "created_at": ts(10),
                        }
                    ],
                )
                with mock.patch.object(auto_integrator, "open_unblock_task") as open_unblock:
                    res = auto_integrator.integrate_candidate(
                        candidate, auto_integrator.Settings(), runner, execute=True, open_unblock=True, gate=gate, config=cfg
                    )
                self.assertEqual(res.action, "waiting")
                open_unblock.assert_not_called()
                self.assertEqual(runner.branch_ci_dispatches, [])

        # 2. Failed Persona Owner Contract (with or without failed Service suites) -> ci-red.
        for extra in (
            [],
            [{"__typename": "CheckRun", "name": "Service suites", "workflowName": "Branch CI Gate", "status": "COMPLETED", "conclusion": "FAILURE", "isRequired": True}],
        ):
            with self.subTest(extra_checks=len(extra)):
                pr_failed = {
                    **base_pr,
                    "statusCheckRollup": self._fast_only_rollup()
                    + [
                        {
                            "__typename": "CheckRun",
                            "name": "Persona Owner Contract / Persona provisioning owner contracts",
                            "workflowName": "Branch CI Gate",
                            "status": "COMPLETED",
                            "conclusion": "FAILURE",
                            "isRequired": False,
                        },
                        *extra,
                    ],
                }
                runner = FakeRunner(pr=pr_failed, branch_ci_runs=[])
                with mock.patch.object(auto_integrator, "open_unblock_task", return_value="UNBLOCK-POC") as open_unblock:
                    res = auto_integrator.integrate_candidate(
                        candidate, auto_integrator.Settings(), runner, execute=True, open_unblock=True, gate=gate, config=cfg
                    )
                self.assertEqual(res.action, "blocked")
                open_unblock.assert_called_once()
                self.assertEqual(open_unblock.call_args.args[1], "ci-red")

        # 3. Pin dispatch merge base failure (e.g. persona-owner-contract.yml drift) -> ci-red with refresh guidance.
        pr_drift = {
            **base_pr,
            "statusCheckRollup": self._fast_only_rollup()
            + [
                {
                    "__typename": "CheckRun",
                    "name": "Pin dispatch merge base",
                    "workflowName": "Branch CI Gate",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                    "isRequired": False,
                },
                {
                    "__typename": "CheckRun",
                    "name": "Service suites",
                    "workflowName": "Branch CI Gate",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                    "isRequired": True,
                },
            ],
        }
        drift_runner = FakeRunner(pr=pr_drift, branch_ci_runs=[])
        with mock.patch.object(auto_integrator, "open_unblock_task", return_value="UNBLOCK-DRIFT") as open_unblock:
            drift_res = auto_integrator.integrate_candidate(
                candidate, auto_integrator.Settings(), drift_runner, execute=True, open_unblock=True, gate=gate, config=cfg
            )
        self.assertEqual(drift_res.action, "blocked")
        self.assertIn("persona-owner-contract.yml", drift_res.detail)
        open_unblock.assert_called_once()
        self.assertEqual(open_unblock.call_args.args[1], "ci-red")

        # 4. Re-push (new head SHA after approval) invalidates prior approval and full CI run.
        new_head = "9" * 40
        pr_repush = {
            **base_pr,
            "headRefOid": new_head,
            "statusCheckRollup": self._fast_only_rollup(),
        }
        repush_runner = FakeRunner(
            pr=pr_repush,
            branch_ci_runs=[
                {
                    "id": 77761,
                    "event": "workflow_dispatch",
                    "head_sha": APPROVED_HEAD,
                    "head_branch": "task/T-POC-GATE",
                    "display_title": f"Branch CI Gate PR#777 {APPROVED_HEAD}",
                    "status": "completed",
                    "conclusion": "success",
                    "created_at": ts(20),
                    "updated_at": ts(10),
                }
            ],
        )
        repush_res = auto_integrator.integrate_candidate(
            candidate, auto_integrator.Settings(), repush_runner, execute=True, open_unblock=False, gate=gate, config=cfg
        )
        self.assertEqual(repush_res.action, "blocked")
        self.assertIn("review-before-merge", repush_res.detail)
        self.assertEqual(repush_runner.branch_ci_dispatches, [])


class BranchCiWorkflowQuotaResilienceTests(unittest.TestCase):
    """Offline regressions for RC1 shared-REST-403 workflow lookup resilience."""

    REPO = "ajoe734/pantheon"
    PR_NUMBER = 9522
    HEAD_SHA = "718410ebe7569129f5f6429e42c3d48f9ecaf54c"
    HEAD_BRANCH = "task/SOURCE-RETENTION-ENABLE-ENFORCE-20261226"
    TASK_ID = "SOURCE-RETENTION-ENABLE-ENFORCE-20261226"
    RUN_ID = 52683358928
    SUITE_ID = "CS_kwDOR5tTNs8AAAAhLl4_9Q"
    BRANCH_CI_WF_ID = 278205246
    CANONICAL_WF_ID = 123
    REQUIRED = (
        "Commit trailers",
        "Runtime mirror guard",
        "Smoke acceptance",
        "Service suites",
        "Pantheon canonical review gate",
    )

    def _fixture(
        self,
    ) -> tuple[
        auto_integrator.TaskCandidate,
        dict[str, Any],
        auto_integrator.ReviewGate,
        dict[str, Any],
    ]:
        candidate = auto_integrator.TaskCandidate(
            task_id=self.TASK_ID,
            title="Enable source retention enforcement",
            owner="Claude",
            reviewer="Codex",
            branch=self.HEAD_BRANCH,
            repository_slug=self.REPO,
            raw_task={
                "status": "review_approved",
                "generation": 1,
                "owner": "Claude",
                "reviewer": "Codex",
                "delivery_binding": {
                    "pr": self.PR_NUMBER,
                    "head_sha": self.HEAD_SHA,
                },
                "review_binding": {
                    "pr": self.PR_NUMBER,
                    "head_sha": self.HEAD_SHA,
                },
            },
        )
        pr = {
            "number": self.PR_NUMBER,
            "title": "Enable source retention enforcement",
            "url": f"https://github.com/{self.REPO}/pull/{self.PR_NUMBER}",
            "headRefName": self.HEAD_BRANCH,
            "headRefOid": self.HEAD_SHA,
            "baseRefName": "dev",
            "isDraft": False,
            "autoMergeRequest": None,
            "state": "OPEN",
            "mergeStateStatus": "CLEAN",
            "reviewDecision": "APPROVED",
            "commits": [
                {"oid": self.HEAD_SHA, "committedDate": "2026-12-30T04:20:00Z"}
            ],
            "statusCheckRollup": [
                {
                    "__typename": "CheckRun",
                    "name": "Commit trailers",
                    "workflowName": "PR Fast CI",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                    "isRequired": True,
                },
                {
                    "__typename": "CheckRun",
                    "name": "Runtime mirror guard",
                    "workflowName": "PR Fast CI",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                    "isRequired": True,
                },
                {
                    "__typename": "StatusContext",
                    "context": "Smoke acceptance",
                    "state": "SUCCESS",
                    "isRequired": True,
                },
                {
                    "__typename": "StatusContext",
                    "context": "Service suites",
                    "state": "SUCCESS",
                    "isRequired": True,
                },
                {
                    "__typename": "StatusContext",
                    "context": "Pantheon canonical review gate",
                    "state": "SUCCESS",
                    "isRequired": True,
                },
            ],
        }
        gate = auto_integrator.ReviewGate(
            state={
                "tasks": [
                    {
                        "id": self.TASK_ID,
                        "title": "Enable source retention enforcement",
                        "status": "review_approved",
                        "owner": "Claude",
                        "reviewer": "Codex",
                    }
                ]
            },
            events=[
                {
                    "ts": "2026-12-30T04:45:00Z",
                    "agent": "Codex",
                    "type": "review_approved",
                    "task_id": self.TASK_ID,
                    "message": "Independent review approved.",
                    "review_binding": {
                        "pr": self.PR_NUMBER,
                        "head_sha": self.HEAD_SHA,
                        "head_branch": self.HEAD_BRANCH,
                        "base": "dev",
                    },
                }
            ],
        )
        cfg = {
            "review_gate": {
                "github_review_bridge_required": True,
                "github_review_identity": "shared",
            },
            "branch_workflow": {
                "task_pr": {"required_status_checks": list(self.REQUIRED)}
            },
        }
        return candidate, pr, gate, cfg

    def _binding(self) -> auto_integrator.github_review_bridge.ReviewBinding:
        return auto_integrator.github_review_bridge.ReviewBinding(
            pr=self.PR_NUMBER,
            head_sha=self.HEAD_SHA,
            head_branch=self.HEAD_BRANCH,
            base="dev",
        )

    def _rest_branch_ci_run(
        self,
        *,
        path: str = ".github/workflows/branch-ci.yml",
        status: str = "completed",
        conclusion: str | None = "success",
        attempt: int = 1,
        started_at: str = "2026-12-30T05:01:10Z",
        updated_at: str = "2026-12-30T05:49:56Z",
        workflow_id: int | None = None,
        run_id: int | None = None,
    ) -> dict[str, Any]:
        repo = {"full_name": self.REPO}
        return {
            "id": self.RUN_ID if run_id is None else run_id,
            "workflow_id": self.BRANCH_CI_WF_ID if workflow_id is None else workflow_id,
            "run_attempt": attempt,
            "run_started_at": started_at,
            "created_at": started_at,
            "updated_at": updated_at,
            "path": path,
            "repository": repo,
            "head_repository": repo,
            "pull_requests": [
                {
                    "number": self.PR_NUMBER,
                    "head": {"sha": self.HEAD_SHA, "ref": self.HEAD_BRANCH},
                    "base": {"ref": "dev"},
                }
            ],
            "event": "workflow_dispatch",
            "head_sha": self.HEAD_SHA,
            "head_branch": self.HEAD_BRANCH,
            "display_title": f"Branch CI Gate PR#{self.PR_NUMBER} {self.HEAD_SHA}",
            "status": status,
            "conclusion": conclusion,
        }

    def _rest_green_jobs(self, *, run_id: int | None = None, attempt: int = 1) -> list[dict[str, Any]]:
        rid = self.RUN_ID if run_id is None else run_id
        steps = {
            "Pin dispatch merge base": "Validate PR and pin merge base",
            "Smoke acceptance": "Prepare merged PR tree",
            "Test sweep (shard 1)": "Prepare merged PR tree",
            "Service suites": "Require every leg to succeed",
        }
        return [
            {
                "id": rid * 10 + idx,
                "name": name,
                "status": "completed",
                "conclusion": "success",
                "head_sha": self.HEAD_SHA,
                "run_id": rid,
                "run_attempt": attempt,
                "steps": [
                    {"name": step, "status": "completed", "conclusion": "success"}
                ],
            }
            for idx, (name, step) in enumerate(steps.items())
        ]

    def _gql_suite(
        self,
        *,
        suite_id: str | None = None,
        status: str = "COMPLETED",
        conclusion: str | None = "SUCCESS",
        event: str = "workflow_dispatch",
        wf_id: int | None = None,
        wf_name: str = "Branch CI Gate",
        wf_state: str = "ACTIVE",
        wf_path: str = ".github/workflows/branch-ci.yml",
        suite_repo: str | None = None,
        head_repo: str | None = None,
        pr_number: int | None = None,
        pr_head_sha: str | None = None,
        pr_head_ref: str | None = None,
        pr_base_ref: str = "dev",
        branch_name: str | None = None,
        run_id: int | None = None,
        attempt: int = 1,
        created_at: str = "2026-12-30T05:01:10Z",
        updated_at: str = "2026-12-30T05:49:56Z",
        display_title: str | None = None,
        matching_prs: list[dict[str, Any]] | None = None,
        matching_prs_has_next: bool = False,
        matching_prs_total: int | None = None,
    ) -> dict[str, Any]:
        repo_name = self.REPO if suite_repo is None else suite_repo
        head_repo_name = self.REPO if head_repo is None else head_repo
        num = self.PR_NUMBER if pr_number is None else pr_number
        rid = self.RUN_ID if run_id is None else run_id
        title = (
            f"Branch CI Gate PR#{num} {self.HEAD_SHA}"
            if display_title is None
            else display_title
        )
        pr_nodes = (
            [
                {
                    "number": num,
                    "headRefName": self.HEAD_BRANCH if pr_head_ref is None else pr_head_ref,
                    "headRefOid": self.HEAD_SHA if pr_head_sha is None else pr_head_sha,
                    "baseRefName": pr_base_ref,
                    "repository": {"nameWithOwner": repo_name},
                    "headRepository": {"nameWithOwner": head_repo_name},
                }
            ]
            if matching_prs is None
            else matching_prs
        )
        return {
            "id": self.SUITE_ID if suite_id is None else suite_id,
            "databaseId": 142479662525,
            "status": status,
            "conclusion": conclusion,
            "createdAt": created_at,
            "updatedAt": updated_at,
            "branch": {"name": self.HEAD_BRANCH if branch_name is None else branch_name},
            "repository": {"nameWithOwner": repo_name},
            "matchingPullRequests": {
                "totalCount": len(pr_nodes) if matching_prs_total is None else matching_prs_total,
                "pageInfo": {"hasNextPage": matching_prs_has_next},
                "nodes": pr_nodes,
            },
            "workflowRun": {
                "databaseId": rid,
                "event": event,
                "displayTitle": title,
                "runAttempt": attempt,
                "createdAt": created_at,
                "updatedAt": updated_at,
                "workflow": {
                    "databaseId": self.BRANCH_CI_WF_ID if wf_id is None else wf_id,
                    "name": wf_name,
                    "state": wf_state,
                },
                "file": {"path": wf_path},
            },
        }

    def _gql_suites_payload(
        self,
        suites: Sequence[Mapping[str, Any]],
        *,
        repo_name: str | None = None,
        commit_oid: str | None = None,
        has_next_page: bool = False,
        total_count: int | None = None,
        errors: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if errors is not None:
            return {"errors": errors}
        return {
            "data": {
                "repository": {
                    "nameWithOwner": self.REPO if repo_name is None else repo_name,
                    "object": {
                        "oid": self.HEAD_SHA if commit_oid is None else commit_oid,
                        "checkSuites": {
                            "totalCount": len(suites) if total_count is None else total_count,
                            "pageInfo": {"hasNextPage": has_next_page},
                            "nodes": list(suites),
                        },
                    },
                }
            }
        }

    def _gql_job_node(
        self,
        job_id: int,
        name: str,
        steps: Sequence[tuple[str, str, str | None]],
        *,
        status: str = "COMPLETED",
        conclusion: str | None = "SUCCESS",
        run_id: int | None = None,
        repo: str | None = None,
        details_url: str | None = None,
        steps_has_next: bool = False,
        steps_total: int | None = None,
    ) -> dict[str, Any]:
        rid = self.RUN_ID if run_id is None else run_id
        rslug = self.REPO if repo is None else repo
        url = (
            f"https://github.com/{rslug}/actions/runs/{rid}/job/{job_id}"
            if details_url is None
            else details_url
        )
        return {
            "databaseId": job_id,
            "name": name,
            "status": status,
            "conclusion": conclusion,
            "detailsUrl": url,
            "steps": {
                "totalCount": len(steps) if steps_total is None else steps_total,
                "pageInfo": {"hasNextPage": steps_has_next},
                "nodes": [
                    {"name": s_name, "status": s_status, "conclusion": s_conc}
                    for s_name, s_status, s_conc in steps
                ],
            },
        }

    def _gql_jobs_payload(
        self,
        job_nodes: Sequence[Mapping[str, Any]],
        *,
        suite_id: str | None = None,
        commit_oid: str | None = None,
        run_id: int | None = None,
        attempt: int = 1,
        status: str = "COMPLETED",
        conclusion: str | None = "SUCCESS",
        has_next_page: bool = False,
        total_count: int | None = None,
        errors: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if errors is not None:
            return {"errors": errors}
        return {
            "data": {
                "node": {
                    "id": self.SUITE_ID if suite_id is None else suite_id,
                    "databaseId": 142479662525,
                    "status": status,
                    "conclusion": conclusion,
                    "commit": {"oid": self.HEAD_SHA if commit_oid is None else commit_oid},
                    "workflowRun": {
                        "databaseId": self.RUN_ID if run_id is None else run_id,
                        "runAttempt": attempt,
                    },
                    "checkRuns": {
                        "totalCount": len(job_nodes) if total_count is None else total_count,
                        "pageInfo": {"hasNextPage": has_next_page},
                        "nodes": list(job_nodes),
                    },
                }
            }
        }

    def _gql_green_jobs(self, *, run_id: int | None = None) -> list[dict[str, Any]]:
        rid = self.RUN_ID if run_id is None else run_id
        return [
            self._gql_job_node(
                163042556689,
                "Pin dispatch merge base",
                [("Validate PR and pin merge base", "COMPLETED", "SUCCESS")],
                run_id=rid,
            ),
            self._gql_job_node(
                163043102587,
                "Smoke acceptance",
                [("Prepare merged PR tree", "COMPLETED", "SUCCESS")],
                run_id=rid,
            ),
            self._gql_job_node(
                163043100614,
                "Test sweep (shard 1)",
                [("Prepare merged PR tree", "COMPLETED", "SUCCESS")],
                run_id=rid,
            ),
            self._gql_job_node(
                163051275418,
                "Service suites",
                [("Require every leg to succeed", "COMPLETED", "SUCCESS")],
                run_id=rid,
            ),
        ]

    def _make_runner(
        self,
        pr: Mapping[str, Any],
        *,
        workflows_error: str = "",
        workflows_payload: Mapping[str, Any] | None = None,
        runs_error: str = "",
        runs_by_wf: Mapping[str, list[dict[str, Any]]] | None = None,
        branch_ci_runs: list[dict[str, Any]] | None = None,
        jobs_error: str = "",
        jobs_list: list[dict[str, Any]] | None = None,
        gql_suites_payload: Any = None,
        gql_suites_payloads: Sequence[Any] | None = None,
        gql_jobs_payload: Any = None,
        gql_error: str = "",
        dispatch_error: str = "",
    ) -> FakeRunner:
        outer = self
        suites_call_index = [0]

        class QuotaRunner(FakeRunner):
            def run(self, args: Sequence[str], **kwargs: Any):  # type: ignore[override]
                cmd = [str(arg) for arg in args]
                joined = " ".join(cmd)
                check = bool(kwargs.get("check", True))
                if (
                    cmd[:2] == ["gh", "api"]
                    and len(cmd) == 3
                    and cmd[2].endswith("/actions/workflows?per_page=100")
                ):
                    self.commands.append(cmd)
                    if workflows_error:
                        if check:
                            raise auto_integrator.CommandFailure(cmd, 1, workflows_error)
                        return completed(cmd, stderr=workflows_error, returncode=1)
                    body = (
                        workflows_payload
                        if workflows_payload is not None
                        else {
                            "workflows": [
                                {"id": outer.CANONICAL_WF_ID, "name": "Canonical Review Gate", "state": "active"},
                                {"id": outer.BRANCH_CI_WF_ID, "name": "Branch CI Gate", "state": "active"},
                            ]
                        }
                    )
                    return completed(cmd, stdout=json.dumps(body))
                if (
                    cmd[:2] == ["gh", "api"]
                    and "/actions/workflows/" in joined
                    and "/runs?" in joined
                    and "POST" not in cmd
                ):
                    self.commands.append(cmd)
                    if runs_error:
                        if check:
                            raise auto_integrator.CommandFailure(cmd, 1, runs_error)
                        return completed(cmd, stderr=runs_error, returncode=1)
                    wf_match = auto_integrator.re.search(r"/actions/workflows/(\d+)/runs\?", cmd[2])
                    wf_key = wf_match.group(1) if wf_match else ""
                    if runs_by_wf is not None and wf_key in runs_by_wf:
                        rows = runs_by_wf[wf_key]
                        return completed(cmd, stdout=json.dumps({"total_count": len(rows), "workflow_runs": rows}))
                    if runs_by_wf is not None:
                        return completed(cmd, stdout=json.dumps({"total_count": 0, "workflow_runs": []}))
                    rows = self._effective_branch_ci_runs()
                    return completed(cmd, stdout=json.dumps({"total_count": len(rows), "workflow_runs": rows}))
                if cmd[:2] == ["gh", "api"] and "/attempts/" in cmd[-1] and "/jobs?" in cmd[-1]:
                    self.commands.append(cmd)
                    if jobs_error:
                        if check:
                            raise auto_integrator.CommandFailure(cmd, 1, jobs_error)
                        return completed(cmd, stderr=jobs_error, returncode=1)
                    rows = jobs_list if jobs_list is not None else outer._rest_green_jobs()
                    return completed(cmd, stdout=json.dumps({"total_count": len(rows), "jobs": rows}))
                if cmd[:2] == ["gh", "api"] and "/dispatches" in joined and "POST" in cmd:
                    self.commands.append(cmd)
                    self.branch_ci_dispatches.append({"cmd": cmd})
                    if dispatch_error:
                        raise auto_integrator.CommandFailure(cmd, 1, dispatch_error)
                    return completed(cmd)
                if cmd[:3] == ["gh", "api", "graphql"]:
                    query_arg = next((c for c in cmd if "query=" in c), "")
                    if "checkSuites(" in query_arg:
                        self.commands.append(cmd)
                        if gql_error:
                            raise auto_integrator.CommandFailure(cmd, 1, gql_error)
                        if gql_suites_payloads is not None:
                            idx = min(suites_call_index[0], len(gql_suites_payloads) - 1)
                            suites_call_index[0] += 1
                            body = gql_suites_payloads[idx]
                        else:
                            body = gql_suites_payload if gql_suites_payload is not None else outer._gql_suites_payload([outer._gql_suite()])
                        return completed(cmd, stdout=json.dumps(body))
                    if "node(id:" in query_arg and "checkRuns(" in query_arg:
                        self.commands.append(cmd)
                        if gql_error:
                            raise auto_integrator.CommandFailure(cmd, 1, gql_error)
                        body = gql_jobs_payload if gql_jobs_payload is not None else outer._gql_jobs_payload(outer._gql_green_jobs())
                        return completed(cmd, stdout=json.dumps(body))
                return super().run(args, **kwargs)

        return QuotaRunner(
            pr=pr,
            branch_ci_runs=(
                branch_ci_runs
                if branch_ci_runs is not None
                else [self._rest_branch_ci_run()]
            ),
            branch_ci_jobs=self._rest_green_jobs(),
        )

    def _merge_commands(self, runner: FakeRunner) -> list[list[str]]:
        return [
            cmd for cmd in runner.commands
            if cmd[:4] == ["gh", "api", "--method", "PUT"] and "/merge" in " ".join(cmd)
        ]

    def _workflow_list_commands(self, runner: FakeRunner) -> list[list[str]]:
        return [
            cmd for cmd in runner.commands
            if cmd[:2] == ["gh", "api"] and len(cmd) == 3 and cmd[2].endswith("/actions/workflows?per_page=100")
        ]

    def test_cross_process_workflow_cache_hit_recovers_rest_403_and_merges(self) -> None:
        candidate, pr, gate, cfg = self._fixture()
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / auto_integrator.DEFAULT_PR_CACHE_FILE
            clock = [1000.0]

            # Process 1: cold cache learns Branch CI Gate workflow_id from REST and persists to disk.
            cache1 = auto_integrator.PrObservationCache(cache_path, now_fn=lambda: clock[0])
            r1 = self._make_runner(pr)
            st1 = auto_integrator.inspect_full_ci_dispatch_state(
                auto_integrator.GitHubJsonCommandRunner(r1, root=REPO_ROOT),
                repository=self.REPO,
                binding=self._binding(),
                observation_cache=cache1,
            )
            self.assertTrue(st1.is_succeeded)
            self.assertEqual(len(self._workflow_list_commands(r1)), 1)
            cache1.save()

            # Process 2: fresh cache instance hits persisted ID on pre-check while
            # workflows inventory returns HTTP 403 and GraphQL is unavailable.
            clock[0] += 300.0
            cache2 = auto_integrator.PrObservationCache(cache_path, now_fn=lambda: clock[0])
            self.assertEqual(
                cache2.get_workflow_id(self.REPO, workflow=auto_integrator.WORKFLOW_KEY_BRANCH_CI),
                str(self.BRANCH_CI_WF_ID),
            )
            self.assertIsNone(cache2.get_workflow_id(self.REPO))
            r2_precheck = self._make_runner(
                pr,
                workflows_error="gh: API rate limit exceeded (HTTP 403)",
                gql_error="gh: GraphQL unavailable",
            )
            st2 = auto_integrator.inspect_full_ci_dispatch_state(
                auto_integrator.GitHubJsonCommandRunner(r2_precheck, root=REPO_ROOT),
                repository=self.REPO,
                binding=self._binding(),
                observation_cache=cache2,
            )
            self.assertTrue(st2.is_succeeded)
            self.assertEqual(len(self._workflow_list_commands(r2_precheck)), 0)

            # Full integration reuses the cached ID on pass 1, then forces one live
            # inventory read at final revalidation and recovers via verified GraphQL.
            r2 = self._make_runner(
                pr,
                workflows_error="gh: API rate limit exceeded (HTTP 403)",
            )
            res = auto_integrator.integrate_candidate(
                candidate,
                auto_integrator.Settings(),
                r2,
                execute=True,
                gate=gate,
                config=cfg,
                observation_cache=cache2,
            )
            self.assertEqual(res.action, "merged")
            self.assertEqual(len(self._workflow_list_commands(r2)), 1)
            self.assertEqual(len(self._merge_commands(r2)), 1)
            self.assertEqual(r2.branch_ci_dispatches, [])
            self.assertTrue(any(cmd[:3] == ["gh", "api", "graphql"] for cmd in r2.commands))

    def test_workflow_cache_expiry_and_idle_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "cache.json"
            clock = [10_000.0]
            cache = auto_integrator.PrObservationCache(cache_path, now_fn=lambda: clock[0])
            cache.set_workflow_id(
                self.REPO,
                str(self.BRANCH_CI_WF_ID),
                workflow=auto_integrator.WORKFLOW_KEY_BRANCH_CI,
            )
            cache.save()

            clock[0] += auto_integrator.PR_CACHE_WORKFLOW_ID_TTL_SECONDS + 1.0
            reloaded = auto_integrator.PrObservationCache(cache_path, now_fn=lambda: clock[0])
            self.assertIsNone(
                reloaded.get_workflow_id(self.REPO, workflow=auto_integrator.WORKFLOW_KEY_BRANCH_CI)
            )
            self.assertFalse(reloaded._dirty)
            reloaded.save()
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            self.assertEqual(raw["workflow_ids"], {})

    def test_workflow_cache_isolates_repo_and_workflow_and_rejects_canonical_alias(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "cache.json"
            clock = [5000.0]
            cache = auto_integrator.PrObservationCache(cache_path, now_fn=lambda: clock[0])
            cache.set_workflow_id(self.REPO, str(self.CANONICAL_WF_ID))
            cache.set_workflow_id(
                "ajoe734/execute-plans",
                "999888",
                workflow=auto_integrator.WORKFLOW_KEY_BRANCH_CI,
            )
            # Canonical gate ID and other repo's Branch CI ID must NEVER leak.
            self.assertIsNone(
                cache.get_workflow_id(self.REPO, workflow=auto_integrator.WORKFLOW_KEY_BRANCH_CI)
            )
            # Refuses to record canonical gate ID under Branch CI key.
            cache.set_workflow_id(
                self.REPO,
                str(self.CANONICAL_WF_ID),
                workflow=auto_integrator.WORKFLOW_KEY_BRANCH_CI,
            )
            self.assertIsNone(
                cache.get_workflow_id(self.REPO, workflow=auto_integrator.WORKFLOW_KEY_BRANCH_CI)
            )
            # Rejects non-digit malformed workflow ID.
            cache.set_workflow_id(
                self.REPO,
                "not-a-digit",
                workflow=auto_integrator.WORKFLOW_KEY_BRANCH_CI,
            )
            self.assertIsNone(
                cache.get_workflow_id(self.REPO, workflow=auto_integrator.WORKFLOW_KEY_BRANCH_CI)
            )
            cache.save()

            # Tampered on-disk JSON aliasing canonical gate ID into branch-ci.yml key is rejected.
            tampered = json.loads(cache_path.read_text(encoding="utf-8"))
            tampered["workflow_ids"][f"{self.REPO}::{auto_integrator.WORKFLOW_KEY_BRANCH_CI}"] = {
                "workflow_id": str(self.CANONICAL_WF_ID),
                "cached_at": clock[0],
            }
            cache_path.write_text(json.dumps(tampered), encoding="utf-8")
            loaded = auto_integrator.PrObservationCache(cache_path, now_fn=lambda: clock[0])
            self.assertIsNone(
                loaded.get_workflow_id(self.REPO, workflow=auto_integrator.WORKFLOW_KEY_BRANCH_CI)
            )
            # Setting canonical gate ID evicts any colliding Branch CI entry.
            loaded.set_workflow_id(self.REPO, str(self.CANONICAL_WF_ID))
            self.assertNotIn(
                f"{self.REPO}::{auto_integrator.WORKFLOW_KEY_BRANCH_CI}",
                loaded.workflow_ids,
            )

    def test_wrong_cached_workflow_id_evicts_and_revalidates_before_dispatch(self) -> None:
        _candidate, pr, _gate, _cfg = self._fixture()
        real_run = self._rest_branch_ci_run()
        wrong_run = self._rest_branch_ci_run(path=".github/workflows/pr-fast-ci.yml")

        for case, runs_by_wf, runs_error in (
            ("wrong_workflow_path", {"999": [wrong_run], str(self.BRANCH_CI_WF_ID): [real_run]}, ""),
            ("cached_id_404", {"999": [], str(self.BRANCH_CI_WF_ID): [real_run]}, "Not Found (HTTP 404)"),
            ("cached_id_empty_not_dispatched", {"999": [], str(self.BRANCH_CI_WF_ID): [real_run]}, ""),
        ):
            with self.subTest(case=case):
                cache = auto_integrator.PrObservationCache()
                cache.set_workflow_id(
                    self.REPO, "999", workflow=auto_integrator.WORKFLOW_KEY_BRANCH_CI
                )

                class CaseRunner(FakeRunner):
                    def run(self, args: Sequence[str], **kwargs: Any):  # type: ignore[override]
                        cmd = [str(arg) for arg in args]
                        if (
                            cmd[:2] == ["gh", "api"]
                            and "/actions/workflows/999/runs?" in cmd[2]
                            and runs_error
                        ):
                            self.commands.append(cmd)
                            raise auto_integrator.CommandFailure(cmd, 1, runs_error)
                        if (
                            cmd[:2] == ["gh", "api"]
                            and len(cmd) == 3
                            and cmd[2].endswith("/actions/workflows?per_page=100")
                        ):
                            self.commands.append(cmd)
                            return completed(
                                cmd,
                                stdout=json.dumps(
                                    {
                                        "workflows": [
                                            {"id": 123, "name": "Canonical Review Gate", "state": "active"},
                                            {"id": 278205246, "name": "Branch CI Gate", "state": "active"},
                                        ]
                                    }
                                ),
                            )
                        if cmd[:2] == ["gh", "api"] and "/actions/workflows/" in cmd[2] and "/runs?" in cmd[2]:
                            self.commands.append(cmd)
                            m = auto_integrator.re.search(r"/actions/workflows/(\d+)/runs\?", cmd[2])
                            rows = runs_by_wf.get(m.group(1) if m else "", [])
                            return completed(
                                cmd,
                                stdout=json.dumps({"total_count": len(rows), "workflow_runs": rows}),
                            )
                        return super().run(args, **kwargs)

                runner = CaseRunner(pr=pr)
                state = auto_integrator.inspect_full_ci_dispatch_state(
                    auto_integrator.GitHubJsonCommandRunner(runner, root=REPO_ROOT),
                    repository=self.REPO,
                    binding=self._binding(),
                    observation_cache=cache,
                )
                self.assertTrue(state.is_succeeded)
                self.assertEqual(state.workflow_id, str(self.BRANCH_CI_WF_ID))
                self.assertEqual(
                    cache.get_workflow_id(self.REPO, workflow=auto_integrator.WORKFLOW_KEY_BRANCH_CI),
                    str(self.BRANCH_CI_WF_ID),
                )
                self.assertGreaterEqual(len(self._workflow_list_commands(runner)), 1)
                self.assertEqual(runner.branch_ci_dispatches, [])

    def test_cold_cache_rest_403_falls_back_to_graphql_and_merges_pr_9522(self) -> None:
        candidate, pr, gate, cfg = self._fixture()
        cache = auto_integrator.PrObservationCache()
        runner = self._make_runner(
            pr,
            workflows_error="gh: API rate limit exceeded (HTTP 403)",
            runs_error="gh: API rate limit exceeded (HTTP 403)",
            jobs_error="gh: API rate limit exceeded (HTTP 403)",
        )
        res = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=True,
            gate=gate,
            config=cfg,
            observation_cache=cache,
        )
        self.assertEqual(res.action, "merged")
        self.assertEqual(len(self._merge_commands(runner)), 1)
        self.assertEqual(runner.branch_ci_dispatches, [])
        self.assertEqual(
            cache.get_workflow_id(self.REPO, workflow=auto_integrator.WORKFLOW_KEY_BRANCH_CI),
            str(self.BRANCH_CI_WF_ID),
        )
        self.assertTrue(any(cmd[:3] == ["gh", "api", "graphql"] for cmd in runner.commands))

    def test_rest_runs_ok_but_rest_jobs_403_falls_back_to_graphql_jobs(self) -> None:
        candidate, pr, gate, cfg = self._fixture()
        cache = auto_integrator.PrObservationCache()
        runner = self._make_runner(
            pr,
            jobs_error="gh: API rate limit exceeded (HTTP 403)",
        )
        res = auto_integrator.integrate_candidate(
            candidate,
            auto_integrator.Settings(),
            runner,
            execute=True,
            gate=gate,
            config=cfg,
            observation_cache=cache,
        )
        self.assertEqual(res.action, "merged")
        self.assertEqual(len(self._merge_commands(runner)), 1)
        self.assertTrue(any(cmd[:3] == ["gh", "api", "graphql"] for cmd in runner.commands))

    def test_graphql_fallback_fails_closed_for_pending_failed_mismatch_and_truncation(self) -> None:
        candidate, pr, gate, cfg = self._fixture()
        err_403 = "gh: API rate limit exceeded (HTTP 403)"
        failed_jobs = [
            self._gql_job_node(
                163042556689,
                "Pin dispatch merge base",
                [("Validate PR and pin merge base", "COMPLETED", "SUCCESS")],
                conclusion="SUCCESS",
            ),
            self._gql_job_node(
                163043102587,
                "Smoke acceptance",
                [("Prepare merged PR tree", "COMPLETED", "SUCCESS")],
                conclusion="FAILURE",
            ),
            self._gql_job_node(
                163043100614,
                "Test sweep (shard 1)",
                [("Prepare merged PR tree", "COMPLETED", "SUCCESS")],
                conclusion="SUCCESS",
            ),
            self._gql_job_node(
                163051275418,
                "Service suites",
                [("Require every leg to succeed", "COMPLETED", "SUCCESS")],
                conclusion="SUCCESS",
            ),
        ]
        incomplete_job = [
            *self._gql_green_jobs()[:-1],
            self._gql_job_node(
                163051275418,
                "Service suites",
                [("Require every leg to succeed", "IN_PROGRESS", None)],
                status="IN_PROGRESS",
                conclusion=None,
            ),
        ]
        missing_pin_jobs = self._gql_green_jobs()[1:]
        missing_merge_tree_jobs = [
            self._gql_green_jobs()[0],
            self._gql_job_node(
                163043102587,
                "Smoke acceptance",
                [("Run tests", "COMPLETED", "SUCCESS")],
            ),
            self._gql_green_jobs()[2],
            self._gql_green_jobs()[3],
        ]

        cases: list[tuple[str, Any, Any, str, str]] = [
            (
                "pending_in_progress",
                self._gql_suites_payload([self._gql_suite(status="IN_PROGRESS", conclusion=None)]),
                None,
                "",
                "waiting",
            ),
            (
                "pending_queued",
                self._gql_suites_payload([self._gql_suite(status="QUEUED", conclusion=None)]),
                None,
                "",
                "waiting",
            ),
            (
                "completed_suite_incomplete_job",
                self._gql_suites_payload([self._gql_suite()]),
                self._gql_jobs_payload(incomplete_job),
                "",
                "waiting",
            ),
            (
                "failed_required_job_blocks_ci_red",
                self._gql_suites_payload([self._gql_suite(conclusion="FAILURE")]),
                self._gql_jobs_payload(failed_jobs, conclusion="FAILURE"),
                "",
                "blocked",
            ),
            (
                "missing_pin_job_waits",
                self._gql_suites_payload([self._gql_suite()]),
                self._gql_jobs_payload(missing_pin_jobs),
                "",
                "waiting",
            ),
            (
                "missing_merge_tree_step_waits",
                self._gql_suites_payload([self._gql_suite()]),
                self._gql_jobs_payload(missing_merge_tree_jobs),
                "",
                "waiting",
            ),
            (
                "different_head_sha",
                self._gql_suites_payload([self._gql_suite(pr_head_sha="b" * 40)]),
                None,
                "",
                "waiting",
            ),
            (
                "different_pr_number",
                self._gql_suites_payload([self._gql_suite(pr_number=9999)]),
                None,
                "",
                "waiting",
            ),
            (
                "wrong_base_branch",
                self._gql_suites_payload([self._gql_suite(pr_base_ref="master")]),
                None,
                "",
                "waiting",
            ),
            (
                "fork_head_repository",
                self._gql_suites_payload([self._gql_suite(head_repo="fork/pantheon")]),
                None,
                "",
                "waiting",
            ),
            (
                "wrong_workflow_only",
                self._gql_suites_payload(
                    [
                        self._gql_suite(
                            wf_name="PR Fast CI",
                            wf_path=".github/workflows/pr-fast-ci.yml",
                            wf_id=469556395,
                        )
                    ]
                ),
                None,
                "",
                "waiting",
            ),
            (
                "mismatched_workflow_name_and_path",
                self._gql_suites_payload(
                    [self._gql_suite(wf_path=".github/workflows/pr-fast-ci.yml")]
                ),
                None,
                "",
                "waiting",
            ),
            (
                "inactive_workflow",
                self._gql_suites_payload([self._gql_suite(wf_state="DISABLED_MANUALLY")]),
                None,
                "",
                "waiting",
            ),
            (
                "truncated_check_suites",
                self._gql_suites_payload([self._gql_suite()], has_next_page=True),
                None,
                "",
                "waiting",
            ),
            (
                "truncated_check_runs",
                self._gql_suites_payload([self._gql_suite()]),
                self._gql_jobs_payload(self._gql_green_jobs(), has_next_page=True),
                "",
                "waiting",
            ),
            (
                "truncated_steps",
                self._gql_suites_payload([self._gql_suite()]),
                self._gql_jobs_payload(
                    [
                        self._gql_job_node(
                            163042556689,
                            "Pin dispatch merge base",
                            [("Validate PR and pin merge base", "COMPLETED", "SUCCESS")],
                            steps_has_next=True,
                        ),
                        *self._gql_green_jobs()[1:],
                    ]
                ),
                "",
                "waiting",
            ),
            (
                "attempt_mismatch_between_queries",
                self._gql_suites_payload([self._gql_suite(attempt=1)]),
                self._gql_jobs_payload(self._gql_green_jobs(), attempt=2),
                "",
                "waiting",
            ),
            (
                "ambiguous_rerun_attempt_order",
                self._gql_suites_payload(
                    [
                        self._gql_suite(
                            suite_id="CS_RERUN",
                            run_id=52683358900,
                            attempt=2,
                            status="COMPLETED",
                            conclusion="FAILURE",
                            created_at="2026-12-30T04:50:00Z",
                            updated_at="2026-12-30T05:15:00Z",
                        ),
                        self._gql_suite(
                            suite_id="CS_NEWER",
                            run_id=52683358928,
                            attempt=1,
                            status="COMPLETED",
                            conclusion="SUCCESS",
                            created_at="2026-12-30T05:01:00Z",
                            updated_at="2026-12-30T05:10:00Z",
                        ),
                    ]
                ),
                None,
                "",
                "waiting",
            ),
            (
                "newer_active_run_beats_older_success",
                self._gql_suites_payload(
                    [
                        self._gql_suite(
                            suite_id="CS_OLD",
                            run_id=52683358900,
                            created_at="2026-12-30T04:50:00Z",
                            updated_at="2026-12-30T04:59:00Z",
                        ),
                        self._gql_suite(
                            suite_id="CS_NEW",
                            run_id=52683358928,
                            status="IN_PROGRESS",
                            conclusion=None,
                            created_at="2026-12-30T05:01:10Z",
                            updated_at="2026-12-30T05:10:00Z",
                        ),
                    ]
                ),
                None,
                "",
                "waiting",
            ),
            (
                "no_matching_run_never_dispatches",
                self._gql_suites_payload(
                    [self._gql_suite(event="pull_request")]
                ),
                None,
                "",
                "waiting",
            ),
            (
                "graphql_also_fails",
                None,
                None,
                "gh: GraphQL unavailable",
                "waiting",
            ),
            (
                "graphql_errors_payload",
                self._gql_suites_payload([], errors=[{"message": "rate limited"}]),
                None,
                "",
                "waiting",
            ),
        ]

        for label, suites_payload, jobs_payload, gql_error, expected_action in cases:
            with self.subTest(case=label):
                runner = self._make_runner(
                    pr,
                    workflows_error=err_403,
                    runs_error=err_403,
                    jobs_error=err_403,
                    gql_suites_payload=suites_payload,
                    gql_jobs_payload=jobs_payload,
                    gql_error=gql_error,
                )
                with mock.patch.object(
                    auto_integrator, "open_unblock_task", return_value="UNBLOCK-GQL"
                ) as open_unblock:
                    res = auto_integrator.integrate_candidate(
                        candidate,
                        auto_integrator.Settings(),
                        runner,
                        execute=True,
                        open_unblock=True,
                        gate=gate,
                        config=cfg,
                        observation_cache=auto_integrator.PrObservationCache(),
                    )
                self.assertEqual(res.action, expected_action)
                self.assertEqual(self._merge_commands(runner), [])
                self.assertEqual(runner.branch_ci_dispatches, [])
                if expected_action == "blocked":
                    open_unblock.assert_called_once()
                    self.assertEqual(open_unblock.call_args.args[1], "ci-red")
                else:
                    open_unblock.assert_not_called()

    def test_rest_403_no_run_does_not_return_not_dispatched(self) -> None:
        runner = self._make_runner(
            self._fixture()[1],
            workflows_error="gh: API rate limit exceeded (HTTP 403)",
            gql_suites_payload=self._gql_suites_payload(
                [self._gql_suite(event="pull_request")]
            ),
        )
        state = auto_integrator.inspect_full_ci_dispatch_state(
            auto_integrator.GitHubJsonCommandRunner(runner, root=REPO_ROOT),
            repository=self.REPO,
            binding=self._binding(),
            observation_cache=auto_integrator.PrObservationCache(),
        )
        self.assertEqual(
            state.status, auto_integrator.github_review_bridge.FULL_CI_STATUS_UNKNOWN
        )
        self.assertEqual(runner.branch_ci_dispatches, [])

    def test_rest_jobs_403_final_revalidation_newer_run_fails_closed(self) -> None:
        candidate, pr, gate, cfg = self._fixture()
        green_suite = self._gql_suite()
        first_suites = self._gql_suites_payload([green_suite])
        for label, extra_suite in (
            (
                "newer_queued_run_on_final_revalidation",
                self._gql_suite(
                    suite_id="CS_NEWER_QUEUED",
                    run_id=52683358929,
                    status="QUEUED",
                    conclusion=None,
                    created_at="2026-12-30T06:05:00Z",
                    updated_at="2026-12-30T06:05:05Z",
                ),
            ),
            (
                "newer_failed_run_on_final_revalidation",
                self._gql_suite(
                    suite_id="CS_NEWER_FAILED",
                    run_id=52683358929,
                    status="COMPLETED",
                    conclusion="FAILURE",
                    created_at="2026-12-30T06:05:00Z",
                    updated_at="2026-12-30T06:20:00Z",
                ),
            ),
        ):
            with self.subTest(case=label):
                final_suites = self._gql_suites_payload([green_suite, extra_suite])
                runner = self._make_runner(
                    pr,
                    jobs_error="gh: API rate limit exceeded (HTTP 403)",
                    gql_suites_payloads=[first_suites, final_suites],
                )
                with mock.patch.object(
                    auto_integrator, "open_unblock_task", return_value="UNBLOCK-GQL"
                ) as open_unblock:
                    res = auto_integrator.integrate_candidate(
                        candidate,
                        auto_integrator.Settings(),
                        runner,
                        execute=True,
                        open_unblock=True,
                        gate=gate,
                        config=cfg,
                        observation_cache=auto_integrator.PrObservationCache(),
                    )
                self.assertEqual(res.action, "waiting")
                self.assertEqual(self._merge_commands(runner), [])
                self.assertEqual(runner.branch_ci_dispatches, [])
                open_unblock.assert_not_called()
                suite_queries = [
                    cmd
                    for cmd in runner.commands
                    if cmd[:3] == ["gh", "api", "graphql"]
                    and any("checkSuites(" in part for part in cmd)
                ]
                self.assertGreaterEqual(len(suite_queries), 2)

    def test_graphql_rerun_attempt_without_per_job_attempt_proof_waits(self) -> None:
        candidate, pr, gate, cfg = self._fixture()
        err_403 = "gh: API rate limit exceeded (HTTP 403)"
        attempt2_suites = self._gql_suites_payload([self._gql_suite(attempt=2)])
        attempt2_jobs = self._gql_jobs_payload(self._gql_green_jobs(), attempt=2)
        for label, kwargs in (
            (
                "cold_cache_all_rest_403_attempt_2_waits",
                {
                    "workflows_error": err_403,
                    "runs_error": err_403,
                    "jobs_error": err_403,
                },
            ),
            (
                "rest_runs_ok_jobs_403_attempt_2_waits",
                {
                    "branch_ci_runs": [self._rest_branch_ci_run(attempt=2)],
                    "jobs_error": err_403,
                },
            ),
        ):
            with self.subTest(case=label):
                runner = self._make_runner(
                    pr,
                    gql_suites_payload=attempt2_suites,
                    gql_jobs_payload=attempt2_jobs,
                    **kwargs,
                )
                with mock.patch.object(
                    auto_integrator, "open_unblock_task", return_value="UNBLOCK-GQL"
                ) as open_unblock:
                    res = auto_integrator.integrate_candidate(
                        candidate,
                        auto_integrator.Settings(),
                        runner,
                        execute=True,
                        open_unblock=True,
                        gate=gate,
                        config=cfg,
                        observation_cache=auto_integrator.PrObservationCache(),
                    )
                self.assertEqual(res.action, "waiting")
                self.assertEqual(self._merge_commands(runner), [])
                self.assertEqual(runner.branch_ci_dispatches, [])
                open_unblock.assert_not_called()

    def test_final_revalidation_rejects_workflow_disabled_after_first_pass(self) -> None:
        outer = self
        candidate, pr, gate, cfg = self._fixture()
        for label, use_cache in (
            ("cache_disabled", False),
            ("initially_empty_cache", True),
        ):
            with self.subTest(case=label):
                workflows_state = ["active"]
                jobs_seen = [0]

                class DisableAfterFirstJobsRunner(FakeRunner):
                    def run(self, args: Sequence[str], **kwargs: Any):  # type: ignore[override]
                        cmd = [str(arg) for arg in args]
                        if (
                            cmd[:2] == ["gh", "api"]
                            and len(cmd) == 3
                            and cmd[2].endswith("/actions/workflows?per_page=100")
                        ):
                            self.commands.append(cmd)
                            body = {
                                "workflows": [
                                    {
                                        "id": outer.CANONICAL_WF_ID,
                                        "name": "Canonical Review Gate",
                                        "state": "active",
                                    },
                                    {
                                        "id": outer.BRANCH_CI_WF_ID,
                                        "name": "Branch CI Gate",
                                        "state": workflows_state[0],
                                    },
                                ]
                            }
                            return completed(cmd, stdout=json.dumps(body))
                        if (
                            cmd[:2] == ["gh", "api"]
                            and "/actions/workflows/" in cmd[2]
                            and "/runs?" in cmd[2]
                        ):
                            self.commands.append(cmd)
                            rows = self._effective_branch_ci_runs()
                            return completed(
                                cmd,
                                stdout=json.dumps({"total_count": len(rows), "workflow_runs": rows}),
                            )
                        if (
                            cmd[:2] == ["gh", "api"]
                            and "/attempts/" in cmd[-1]
                            and "/jobs?" in cmd[-1]
                        ):
                            self.commands.append(cmd)
                            jobs_seen[0] += 1
                            if jobs_seen[0] == 1:
                                workflows_state[0] = "disabled_manually"
                            rows = outer._rest_green_jobs()
                            return completed(
                                cmd,
                                stdout=json.dumps({"total_count": len(rows), "jobs": rows}),
                            )
                        return super().run(args, **kwargs)

                runner = DisableAfterFirstJobsRunner(
                    pr=pr,
                    branch_ci_runs=[self._rest_branch_ci_run()],
                    branch_ci_jobs=self._rest_green_jobs(),
                )
                cache = auto_integrator.PrObservationCache() if use_cache else None
                with mock.patch.object(
                    auto_integrator, "open_unblock_task", return_value="UNBLOCK-WF"
                ) as open_unblock:
                    res = auto_integrator.integrate_candidate(
                        candidate,
                        auto_integrator.Settings(),
                        runner,
                        execute=True,
                        open_unblock=True,
                        gate=gate,
                        config=cfg,
                        observation_cache=cache,
                    )
                self.assertEqual(res.action, "waiting")
                self.assertEqual(len(self._workflow_list_commands(runner)), 2)
                self.assertEqual(self._merge_commands(runner), [])
                self.assertEqual(runner.branch_ci_dispatches, [])
                open_unblock.assert_not_called()
                if cache is not None:
                    self.assertIsNone(
                        cache.get_workflow_id(
                            self.REPO,
                            workflow=auto_integrator.WORKFLOW_KEY_BRANCH_CI,
                        )
                    )

    def test_warm_cache_historical_success_does_not_merge_when_replacement_workflow_is_active_and_queued(self) -> None:
        candidate, pr, gate, cfg = self._fixture()
        replacement_wf_id = 278205247
        replacement_run_id = 52683358999
        err_403 = "gh: API rate limit exceeded (HTTP 403)"
        old_run = self._rest_branch_ci_run(
            workflow_id=self.BRANCH_CI_WF_ID,
            run_id=self.RUN_ID,
        )
        queued_replacement_run = self._rest_branch_ci_run(
            workflow_id=replacement_wf_id,
            run_id=replacement_run_id,
            status="queued",
            conclusion=None,
            started_at="2026-12-30T06:10:00Z",
            updated_at="2026-12-30T06:10:05Z",
        )
        cases = (
            (
                "rest_shows_old_disabled_replacement_active_queued",
                {
                    "workflows_payload": {
                        "workflows": [
                            {"id": self.CANONICAL_WF_ID, "name": "Canonical Review Gate", "state": "active"},
                            {"id": self.BRANCH_CI_WF_ID, "name": "Branch CI Gate", "state": "disabled_manually"},
                            {"id": replacement_wf_id, "name": "Branch CI Gate", "state": "active"},
                        ]
                    },
                    "runs_by_wf": {
                        str(self.BRANCH_CI_WF_ID): [old_run],
                        str(replacement_wf_id): [queued_replacement_run],
                    },
                },
                1,
                str(replacement_wf_id),
            ),
            (
                "rest_403_graphql_old_disabled_replacement_active_queued",
                {
                    "workflows_error": err_403,
                    "runs_by_wf": {str(self.BRANCH_CI_WF_ID): [old_run]},
                    "gql_suites_payload": self._gql_suites_payload(
                        [
                            self._gql_suite(
                                suite_id="CS_OLD_DISABLED",
                                wf_id=self.BRANCH_CI_WF_ID,
                                wf_state="DISABLED_MANUALLY",
                                run_id=self.RUN_ID,
                            ),
                            self._gql_suite(
                                suite_id="CS_NEW_QUEUED",
                                wf_id=replacement_wf_id,
                                wf_state="ACTIVE",
                                run_id=replacement_run_id,
                                status="QUEUED",
                                conclusion=None,
                                created_at="2026-12-30T06:10:00Z",
                                updated_at="2026-12-30T06:10:05Z",
                            ),
                        ]
                    ),
                },
                1,
                str(self.BRANCH_CI_WF_ID),
            ),
            (
                "rest_403_graphql_only_replacement_active_queued",
                {
                    "workflows_error": err_403,
                    "runs_by_wf": {str(self.BRANCH_CI_WF_ID): [old_run]},
                    "gql_suites_payload": self._gql_suites_payload(
                        [
                            self._gql_suite(
                                suite_id="CS_NEW_QUEUED",
                                wf_id=replacement_wf_id,
                                wf_state="ACTIVE",
                                run_id=replacement_run_id,
                                status="QUEUED",
                                conclusion=None,
                                created_at="2026-12-30T06:10:00Z",
                                updated_at="2026-12-30T06:10:05Z",
                            ),
                        ]
                    ),
                },
                1,
                str(replacement_wf_id),
            ),
            (
                "rest_403_and_graphql_unavailable_never_merges_from_cache",
                {
                    "workflows_error": err_403,
                    "runs_by_wf": {str(self.BRANCH_CI_WF_ID): [old_run]},
                    "gql_error": "gh: GraphQL unavailable",
                },
                1,
                str(self.BRANCH_CI_WF_ID),
            ),
        )
        for label, runner_kwargs, expected_wf_reads, expected_cached_id in cases:
            with self.subTest(case=label):
                cache = auto_integrator.PrObservationCache()
                cache.set_workflow_id(
                    self.REPO,
                    str(self.BRANCH_CI_WF_ID),
                    workflow=auto_integrator.WORKFLOW_KEY_BRANCH_CI,
                )
                runner = self._make_runner(pr, **runner_kwargs)
                with mock.patch.object(
                    auto_integrator, "open_unblock_task", return_value="UNBLOCK-WF"
                ) as open_unblock:
                    res = auto_integrator.integrate_candidate(
                        candidate,
                        auto_integrator.Settings(),
                        runner,
                        execute=True,
                        open_unblock=True,
                        gate=gate,
                        config=cfg,
                        observation_cache=cache,
                    )
                self.assertEqual(res.action, "waiting")
                self.assertEqual(len(self._workflow_list_commands(runner)), expected_wf_reads)
                self.assertEqual(self._merge_commands(runner), [])
                self.assertEqual(runner.branch_ci_dispatches, [])
                open_unblock.assert_not_called()
                self.assertEqual(
                    cache.get_workflow_id(
                        self.REPO,
                        workflow=auto_integrator.WORKFLOW_KEY_BRANCH_CI,
                    ),
                    expected_cached_id,
                )

    def test_conflicting_live_rest_and_graphql_workflow_ids_fail_closed_without_overwriting_cache(self) -> None:
        candidate, pr, gate, cfg = self._fixture()
        live_wf_id = 278205247
        err_403 = "gh: API rate limit exceeded (HTTP 403)"
        live_workflows = {
            "workflows": [
                {"id": self.CANONICAL_WF_ID, "name": "Canonical Review Gate", "state": "active"},
                {"id": live_wf_id, "name": "Branch CI Gate", "state": "active"},
            ]
        }
        run_without_wf_id = self._rest_branch_ci_run(workflow_id=live_wf_id)
        run_without_wf_id.pop("workflow_id", None)
        cases = (
            (
                "rest_runs_403_graphql_conflicting_wf_id_waits",
                {
                    "workflows_payload": live_workflows,
                    "runs_error": err_403,
                    "gql_suites_payload": self._gql_suites_payload(
                        [self._gql_suite(wf_id=self.BRANCH_CI_WF_ID)]
                    ),
                },
                "waiting",
                0,
            ),
            (
                "rest_jobs_403_run_with_wf_id_graphql_conflicting_wf_id_waits",
                {
                    "workflows_payload": live_workflows,
                    "runs_by_wf": {
                        str(live_wf_id): [self._rest_branch_ci_run(workflow_id=live_wf_id)]
                    },
                    "jobs_error": err_403,
                    "gql_suites_payload": self._gql_suites_payload(
                        [self._gql_suite(wf_id=self.BRANCH_CI_WF_ID)]
                    ),
                },
                "waiting",
                0,
            ),
            (
                "rest_jobs_403_run_omitting_wf_id_graphql_conflicting_wf_id_waits",
                {
                    "workflows_payload": live_workflows,
                    "runs_by_wf": {str(live_wf_id): [run_without_wf_id]},
                    "jobs_error": err_403,
                    "gql_suites_payload": self._gql_suites_payload(
                        [self._gql_suite(wf_id=self.BRANCH_CI_WF_ID)]
                    ),
                },
                "waiting",
                0,
            ),
            (
                "valid_403_recovery_matching_wf_id_merges",
                {
                    "workflows_payload": live_workflows,
                    "runs_error": err_403,
                    "gql_suites_payload": self._gql_suites_payload(
                        [self._gql_suite(wf_id=live_wf_id)]
                    ),
                },
                "merged",
                1,
            ),
        )
        for label, runner_kwargs, expected_action, expected_merges in cases:
            with self.subTest(case=label):
                cache = auto_integrator.PrObservationCache()
                runner = self._make_runner(pr, **runner_kwargs)
                with mock.patch.object(
                    auto_integrator, "open_unblock_task", return_value="UNBLOCK-WF"
                ) as open_unblock:
                    res = auto_integrator.integrate_candidate(
                        candidate,
                        auto_integrator.Settings(),
                        runner,
                        execute=True,
                        open_unblock=True,
                        gate=gate,
                        config=cfg,
                        observation_cache=cache,
                    )
                self.assertEqual(res.action, expected_action)
                self.assertEqual(len(self._merge_commands(runner)), expected_merges)
                self.assertEqual(runner.branch_ci_dispatches, [])
                open_unblock.assert_not_called()
                self.assertEqual(
                    cache.get_workflow_id(
                        self.REPO,
                        workflow=auto_integrator.WORKFLOW_KEY_BRANCH_CI,
                    ),
                    str(live_wf_id),
                )


if __name__ == "__main__":
    unittest.main()
