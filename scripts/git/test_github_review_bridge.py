#!/usr/bin/env python3
from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path
from typing import Any, Mapping, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))

import github_review_bridge as bridge


HEAD = "a" * 40
REPOSITORY = "ajoe734/pantheon"
PR_URL = "https://github.com/ajoe734/pantheon/pull/4269"


class FakeRunner:
    def __init__(
        self,
        *,
        review_error: str = "",
        context_required: bool = True,
        actual_head: str = HEAD,
        head_branch: str = "task/AUDIT-001",
        dispatch_error: str = "",
        pr_state: str = "OPEN",
        merge_state: str = "CLEAN",
        auto_merge_request: Mapping[str, Any] | None = None,
        base_sha: str = "c" * 40,
        compare_status: str = "ahead",
        behind_by: int = 0,
        base_advance_status: str = "ahead",
        base_advance_behind_by: int = 0,
        manifest_payload: Mapping[str, Any] | None = None,
        base_manifest_payload: Mapping[str, Any] | None = None,
        base_manifest_missing: bool = False,
        base_manifest_error: str = "",
        pr_files: Sequence[Mapping[str, Any]] | None = None,
        pr_files_by_page: Mapping[int, Sequence[Mapping[str, Any]]] | None = None,
        is_draft: bool = False,
        workflow_id: int = 842691579,
        workflow_path: str = ".github/workflows/canonical-review-gate.yml",
        workflow_name: str = "Canonical Review Gate",
        dispatch_requires_delivery_class: bool = False,
    ) -> None:
        self.review_error = review_error
        self.context_required = context_required
        self.actual_head = actual_head
        self.head_branch = head_branch
        self.dispatch_error = dispatch_error
        self.pr_state = pr_state
        self.merge_state = merge_state
        self.auto_merge_request = auto_merge_request
        self.base_sha = base_sha
        self.compare_status = compare_status
        self.behind_by = behind_by
        self.base_advance_status = base_advance_status
        self.base_advance_behind_by = base_advance_behind_by
        self.manifest_payload = (
            dict(manifest_payload)
            if manifest_payload is not None
            else {"type": "file", "sha": "d" * 40}
        )
        self.base_manifest_payload = (
            dict(base_manifest_payload)
            if base_manifest_payload is not None
            else {"type": "file", "sha": "e" * 40}
        )
        self.base_manifest_missing = base_manifest_missing
        self.base_manifest_error = base_manifest_error
        self.pr_files = [dict(item) for item in (pr_files or [])]
        self.pr_files_by_page = (
            {page: [dict(item) for item in items] for page, items in pr_files_by_page.items()}
            if pr_files_by_page is not None
            else {}
        )
        self.is_draft = is_draft
        self.workflow_id = workflow_id
        self.workflow_path = workflow_path
        self.workflow_name = workflow_name
        self.dispatch_requires_delivery_class = dispatch_requires_delivery_class
        self.reviews: list[dict[str, Any]] = []
        self.statuses: list[dict[str, Any]] = []
        self.calls: list[tuple[list[str], Mapping[str, Any] | None]] = []
        self.tag_refs: dict[str, dict[str, Any]] = {}
        self.tag_objects: dict[str, dict[str, Any]] = {}
        self.dispatches: list[dict[str, Any]] = []
        self.commits: dict[str, dict[str, Any]] = {}
        self._next_tag_sha = 200

    def run_json(
        self,
        args: Sequence[str],
        *,
        payload: Mapping[str, Any] | None = None,
    ) -> Any:
        command = [str(arg) for arg in args]
        self.calls.append((command, payload))
        joined = " ".join(command)
        if command[:3] == ["gh", "pr", "view"]:
            return {
                "number": 4269,
                "url": PR_URL,
                "state": self.pr_state,
                "headRefName": self.head_branch,
                "headRefOid": self.actual_head,
                "baseRefName": "dev",
                "isDraft": self.is_draft,
                "mergeStateStatus": self.merge_state,
                "autoMergeRequest": self.auto_merge_request,
            }
        if joined == f"gh api repos/{REPOSITORY}/git/ref/heads/dev":
            return {"ref": "refs/heads/dev", "object": {"sha": self.base_sha, "type": "commit"}}
        if joined == (
            f"gh api repos/{REPOSITORY}/compare/{self.base_sha}...{self.actual_head}"
        ):
            return {"status": self.compare_status, "behind_by": self.behind_by}
        if joined == (
            f"gh api repos/{REPOSITORY}/compare/{'c' * 40}...{self.base_sha}"
        ):
            return {
                "status": self.base_advance_status,
                "behind_by": self.base_advance_behind_by,
            }
        if joined.startswith(f"gh api repos/{REPOSITORY}/contents/"):
            if joined.endswith(f"?ref={self.base_sha}"):
                if self.base_manifest_missing:
                    raise bridge.GitHubReviewBridgeError("Not Found (HTTP 404)")
                if self.base_manifest_error:
                    raise bridge.GitHubReviewBridgeError(self.base_manifest_error)
                return dict(self.base_manifest_payload)
            return dict(self.manifest_payload)
        if "/pulls/4269/files" in joined or re.search(r"/pulls/\d+/files", joined):
            page_match = re.search(r"[?&]page=(\d+)", joined)
            page = int(page_match.group(1)) if page_match else 1
            if self.pr_files_by_page:
                return [dict(item) for item in self.pr_files_by_page.get(page, [])]
            per_page_match = re.search(r"[?&]per_page=(\d+)", joined)
            per_page = int(per_page_match.group(1)) if per_page_match else 100
            start = (page - 1) * per_page
            end = start + per_page
            return [dict(item) for item in self.pr_files[start:end]]
        commit_prefix = f"repos/{REPOSITORY}/commits/"
        if (
            joined.startswith(f"gh api {commit_prefix}")
            and "/" not in command[-1][len(commit_prefix) :]
        ):
            head = command[-1][len(commit_prefix) :].partition("?")[0]
            payload = self.commits.get(head)
            if payload is None:
                raise bridge.GitHubReviewBridgeError("Not Found (HTTP 404)")
            return dict(payload)
        if joined.endswith("/pulls/4269/reviews?per_page=100"):
            return list(self.reviews)
        if "/pulls/4269/reviews" in joined and "--method POST" in joined:
            assert payload is not None
            if self.review_error and payload["event"] in ("APPROVE", "REQUEST_CHANGES"):
                raise bridge.GitHubReviewBridgeError(self.review_error)
            self.reviews.append(
                {
                    "id": 91 + len(self.reviews),
                    "state": (
                        "APPROVED"
                        if payload["event"] == "APPROVE"
                        else (
                            "COMMENTED"
                            if payload["event"] == "COMMENT"
                            else "CHANGES_REQUESTED"
                        )
                    ),
                    "commit_id": payload["commit_id"],
                    "body": payload["body"],
                }
            )
            return dict(self.reviews[-1])
        if joined.endswith("/protection/required_status_checks"):
            contexts = [bridge.CANONICAL_REVIEW_CONTEXT] if self.context_required else []
            return {"contexts": contexts, "checks": []}
        if joined == f"gh api repos/{REPOSITORY}/actions/workflows?per_page=100":
            return {
                "total_count": 1,
                "workflows": [
                    {
                        "id": self.workflow_id,
                        "name": self.workflow_name,
                        "path": self.workflow_path,
                        "state": "active",
                    }
                ],
            }
        if joined.endswith(f"/commits/{HEAD}/statuses?per_page=100"):
            return list(reversed(self.statuses))
        if f"/statuses/{HEAD}" in joined and "--method POST" in joined:
            assert payload is not None
            self.statuses.append(
                {
                    "id": 101,
                    "state": payload["state"],
                    "context": payload["context"],
                    "target_url": payload["target_url"],
                }
            )
            return dict(self.statuses[-1])
        if (
            joined.startswith(f"gh api --method DELETE repos/{REPOSITORY}/git/refs/tags/")
            or ("--method DELETE" in joined and f"repos/{REPOSITORY}/git/refs/tags/" in joined)
        ):
            tag_name = command[-1].rsplit("git/refs/tags/", 1)[-1].replace("%2F", "/")
            ref = f"refs/tags/{tag_name}"
            self.tag_refs.pop(ref, None)
            return {}
        if joined.startswith(f"gh api repos/{REPOSITORY}/git/refs/tags/") and "--method" not in joined:
            tag_name = command[-1].rsplit("git/refs/tags/", 1)[-1].replace("%2F", "/")
            ref = f"refs/tags/{tag_name}"
            existing = self.tag_refs.get(ref)
            if existing is None:
                raise bridge.GitHubReviewBridgeError("Not Found (HTTP 404)")
            return dict(existing)
        if joined.startswith(f"gh api repos/{REPOSITORY}/git/tags/") and "--method" not in joined:
            tag_sha = command[-1].rsplit("git/tags/", 1)[-1]
            tag_obj = self.tag_objects.get(tag_sha)
            if tag_obj is None:
                raise bridge.GitHubReviewBridgeError("Not Found (HTTP 404)")
            return dict(tag_obj)
        if f"repos/{REPOSITORY}/git/tags" in joined and "--method POST" in joined:
            assert payload is not None
            self._next_tag_sha += 1
            tag_sha = f"{self._next_tag_sha:040x}"
            tag_obj = {
                "sha": tag_sha,
                "tag": payload["tag"],
                "message": payload["message"],
                "object": {"sha": payload.get("object") or HEAD, "type": payload.get("type") or "commit"},
            }
            self.tag_objects[tag_sha] = tag_obj
            return dict(tag_obj)
        if f"repos/{REPOSITORY}/git/refs" in joined and "--method POST" in joined and "refs%2Ftags" not in joined:
            assert payload is not None
            ref_payload = {"ref": payload["ref"], "object": {"sha": payload["sha"], "type": "tag"}}
            self.tag_refs[payload["ref"]] = ref_payload
            return dict(ref_payload)
        if (
            f"repos/{REPOSITORY}/actions/workflows/"
            f"{self.workflow_id}/dispatches" in joined
            and "--method POST" in joined
        ):
            if self.dispatch_error:
                raise bridge.GitHubReviewBridgeError(self.dispatch_error)
            assert payload is not None
            if (
                self.dispatch_requires_delivery_class
                and bridge.WORKFLOW_DISPATCH_DELIVERY_CLASS_INPUT
                not in payload.get("inputs", {})
            ):
                raise bridge.GitHubReviewBridgeError(
                    "gh: Required input 'delivery_class' not provided (HTTP 422)"
                )
            self.dispatches.append(dict(payload))
            return None
        raise AssertionError(f"unexpected fake gh call: {command}")


def binding() -> dict[str, Any]:
    return {
        "pr": 4269,
        "head_sha": HEAD,
        "head_branch": "task/AUDIT-001",
        "base": "dev",
    }


class GitHubReviewBridgeTests(unittest.TestCase):
    def test_operator_acceptance_publishes_distinct_exact_head_proof_without_review(self) -> None:
        runner = FakeRunner()
        result = bridge.bridge_operator_acceptance(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Human/Ops",
            message="Operator accepts this exact head without another reviewer pass.",
            binding=binding(),
            runner=runner,
        )

        self.assertEqual(result["mode"], "operator_exact_head")
        self.assertEqual(result["decision"], bridge.OPERATOR_ACCEPT)
        self.assertEqual(runner.reviews, [])
        self.assertEqual(
            result["operator_acceptance_proof_ref"],
            f"refs/tags/pantheon-review/operator-accept/{HEAD}",
        )
        self.assertEqual(len(runner.dispatches), 1)

    def test_operator_acceptance_rejects_non_operator_actor(self) -> None:
        with self.assertRaisesRegex(bridge.GitHubReviewBridgeError, "Human/Ops"):
            bridge.bridge_operator_acceptance(
                repository=REPOSITORY,
                task_id="AUDIT-001",
                actor="Claude",
                message="Not an operator acceptance.",
                binding=binding(),
                runner=FakeRunner(),
            )

    def test_operator_acceptance_records_frozen_and_current_base_evidence(self) -> None:
        frozen = bridge.validate_review_admission(
            repository=REPOSITORY,
            binding=binding(),
            review_file="docs/evidence/AUDIT-001/evidence.json",
            runner=FakeRunner(),
        ).as_dict()
        current = bridge.revalidate_review_admission(
            repository=REPOSITORY,
            delivery_binding=frozen,
            allow_base_advance=True,
            runner=FakeRunner(
                base_sha="e" * 40,
                compare_status="diverged",
                behind_by=2,
            ),
        )

        result = bridge.bridge_operator_acceptance(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Human/Ops",
            message="Operator accepts a frozen exact head after a linear base advance.",
            binding=frozen,
            current_admission=current,
            runner=FakeRunner(),
        )

        self.assertEqual(result["frozen_base_sha"], "c" * 40)
        self.assertEqual(result["current_base_sha"], "e" * 40)

    def test_result_evidence_validator_rejects_head_drift(self) -> None:
        runner = FakeRunner()
        result = bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="approve",
            message="Exact-head review passed.",
            binding=binding(),
            runner=runner,
        ).as_dict()
        result["head_sha"] = "b" * 40

        with self.assertRaisesRegex(
            bridge.GitHubReviewBridgeError, "exact-head mismatch"
        ):
            bridge.validate_result_evidence(
                result,
                repository=REPOSITORY,
                actor="Codex2",
                decision="approve",
                binding=binding(),
            )

    def test_result_evidence_validator_rejects_missing_mode_evidence(self) -> None:
        runner = FakeRunner()
        result = bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="approve",
            message="Exact-head review passed.",
            binding=binding(),
            runner=runner,
        ).as_dict()
        result.pop("github_review_id")

        with self.assertRaisesRegex(
            bridge.GitHubReviewBridgeError, "no recognized approve evidence"
        ):
            bridge.validate_result_evidence(
                result,
                repository=REPOSITORY,
                actor="Codex2",
                decision="approve",
                binding=binding(),
            )

    def test_task_brief_only_successor_carry_forward_exception_is_retired(self) -> None:
        """OPS-LEGACY-REVIEW-RETIRE-001: the generated-brief carry-forward
        exception (task_brief_only_successor / carry_approval_to_task_brief_
        only_successor / publish_task_brief_only_successor_proof) must not
        exist. A brief-only successor commit is now just an unreviewed head
        like any other -- see task_review_merge_gate's
        ``test_task_brief_only_successor_is_rejected_without_a_fresh_review``
        for the end-to-end rejection this retirement now requires."""

        for retired_name in (
            "task_brief_only_successor",
            "carry_approval_to_task_brief_only_successor",
            "publish_task_brief_only_successor_proof",
        ):
            self.assertFalse(
                hasattr(bridge, retired_name),
                f"{retired_name} must be retired from github_review_bridge",
            )

    def test_approve_records_real_review_and_proof_tag(self) -> None:
        runner = FakeRunner()

        result = bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="approve",
            message="Exact-head review passed.",
            binding=binding(),
            runner=runner,
        )

        self.assertEqual(result.mode, "pull_request_review")
        self.assertEqual(result.github_review_id, 91)
        self.assertIsNone(result.status_context)
        self.assertIsNone(result.status_state)
        self.assertEqual(runner.reviews[0]["commit_id"], HEAD)
        self.assertEqual(runner.statuses, [])
        expected_ref = f"refs/tags/pantheon-review/approve/{HEAD}"
        self.assertEqual(result.review_proof_ref, expected_ref)
        self.assertIn(expected_ref, runner.tag_refs)

    def test_approve_proof_tag_is_idempotent_on_retry(self) -> None:
        """A retried approve on the same head must not fail because the tag
        already exists (SUP-REVIEW-GATE-GIT-NATIVE-PROOF-20260804)."""

        runner = FakeRunner()
        first = bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="approve",
            message="First attempt.",
            binding=binding(),
            runner=runner,
        )
        tag_calls_after_first = sum(
            1 for command, _ in runner.calls if "git/tags" in " ".join(command) and "POST" in " ".join(command)
        )
        second = bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="approve",
            message="Retried attempt, same head.",
            binding=binding(),
            runner=runner,
        )
        tag_calls_after_second = sum(
            1 for command, _ in runner.calls if "git/tags" in " ".join(command) and "POST" in " ".join(command)
        )
        self.assertEqual(first.review_proof_ref, second.review_proof_ref)
        self.assertEqual(tag_calls_after_first, tag_calls_after_second)

    def test_same_intent_nonce_replays_review_and_tag_idempotently(self) -> None:
        runner = FakeRunner()
        nonce = "1" * 32
        first = bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="approve",
            message="First phase-two attempt.",
            binding=binding(),
            intent_nonce=nonce,
            runner=runner,
        )
        second = bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="approve",
            message="Crash retry with the same nonce.",
            binding=binding(),
            intent_nonce=nonce,
            runner=runner,
        )

        self.assertEqual(first.intent_nonce, nonce)
        self.assertEqual(second.intent_nonce, nonce)
        self.assertEqual(len(runner.reviews), 1)
        self.assertEqual(runner.statuses, [])
        self.assertEqual(first.review_proof_ref, second.review_proof_ref)

    def test_new_intent_nonce_does_not_reuse_orphan_review_authority(self) -> None:
        runner = FakeRunner()
        bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="approve",
            message="Orphaned first intent.",
            binding=binding(),
            intent_nonce="1" * 32,
            runner=runner,
        )
        bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="approve",
            message="Fresh canonical intent.",
            binding=binding(),
            intent_nonce="2" * 32,
            runner=runner,
        )

        self.assertEqual(len(runner.reviews), 2)
        self.assertEqual(runner.statuses, [])

    def test_reopen_pushes_a_distinct_proof_tag_namespace(self) -> None:
        runner = FakeRunner()
        result = bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="reopen",
            message="Matrix row is stale.",
            binding=binding(),
            runner=runner,
        )
        self.assertEqual(result.review_proof_ref, f"refs/tags/pantheon-review/reopen/{HEAD}")
        self.assertEqual(len(runner.dispatches), 1)
        self.assertEqual(runner.dispatches[0]["ref"], "dev")

    def test_self_review_failure_fails_closed_without_pat_status_fallback(self) -> None:
        runner = FakeRunner(
            review_error="Can not approve your own pull request",
            context_required=True,
        )

        with self.assertRaisesRegex(
            bridge.GitHubReviewBridgeError,
            "not recorded as a GitHub review.*approve your own",
        ):
            bridge.bridge_review_decision(
                repository=REPOSITORY,
                task_id="AUDIT-001",
                actor="Codex2",
                decision="approve",
                message="Independent fleet review passed.",
                binding=binding(),
                runner=runner,
            )

        self.assertEqual(runner.statuses, [])

    def test_internal_approval_fails_when_no_github_path_is_recognized(self) -> None:
        runner = FakeRunner(
            review_error="Can not approve your own pull request",
            context_required=False,
        )

        with self.assertRaisesRegex(
            bridge.GitHubReviewBridgeError,
            "not recorded as a GitHub review",
        ):
            bridge.bridge_review_decision(
                repository=REPOSITORY,
                task_id="AUDIT-001",
                actor="Codex2",
                decision="approve",
                message="Internal only.",
                binding=binding(),
                runner=runner,
            )

        self.assertEqual(runner.statuses, [])

    def test_reopen_failure_fails_closed_without_pat_status_fallback(self) -> None:
        runner = FakeRunner(
            review_error="Can not request changes on your own pull request",
            context_required=True,
        )

        with self.assertRaisesRegex(
            bridge.GitHubReviewBridgeError,
            "not recorded as a GitHub review.*request changes on your own",
        ):
            bridge.bridge_review_decision(
                repository=REPOSITORY,
                task_id="AUDIT-001",
                actor="Codex2",
                decision="reopen",
                message="Matrix row is stale.",
                binding=binding(),
                runner=runner,
            )

        self.assertEqual(runner.statuses, [])

    def test_head_mismatch_fails_before_any_github_write(self) -> None:
        runner = FakeRunner(actual_head="b" * 40)

        with self.assertRaisesRegex(
            bridge.ReviewBindingMismatch,
            "no longer matches reviewed identity",
        ):
            bridge.bridge_review_decision(
                repository=REPOSITORY,
                task_id="AUDIT-001",
                actor="Codex2",
                decision="approve",
                message="Stale review.",
                binding=binding(),
                runner=runner,
            )

        mutation_calls = [
            command
            for command, _payload in runner.calls
            if "--method" in command and "POST" in command
        ]
        self.assertEqual(mutation_calls, [])

    def test_handoff_validator_uses_the_same_exact_pr_snapshot(self) -> None:
        runner = FakeRunner()

        validated = bridge.validate_review_binding(
            repository=REPOSITORY,
            binding=binding(),
            runner=runner,
        )

        self.assertEqual(validated.head_sha, HEAD)
        self.assertEqual(validated.pr, 4269)
        mutation_calls = [
            command
            for command, _payload in runner.calls
            if "--method" in command and "POST" in command
        ]
        self.assertEqual(mutation_calls, [])

    def test_review_admission_freezes_manifest_base_and_merge_method(self) -> None:
        runner = FakeRunner()
        admitted = bridge.validate_review_admission(
            repository=REPOSITORY,
            binding=binding(),
            review_file="docs/evidence/AUDIT-001/evidence.json",
            runner=runner,
        )

        self.assertEqual(
            admitted.as_dict(),
            {
                **binding(),
                "base_sha": "c" * 40,
                "required_merge_method": "MERGE",
                "evidence_manifest": {
                    "path": "docs/evidence/AUDIT-001/evidence.json",
                    "blob_sha": "d" * 40,
                },
            },
        )
        pr_view = next(command for command, _payload in runner.calls if command[:3] == ["gh", "pr", "view"])
        self.assertNotIn("baseRefOid", pr_view[-1])
        self.assertIn(
            ["gh", "api", f"repos/{REPOSITORY}/git/ref/heads/dev"],
            [command for command, _payload in runner.calls],
        )

    def test_review_admission_rejects_invalid_base_ref_response(self) -> None:
        runner = FakeRunner(base_sha="not-a-commit")

        with self.assertRaisesRegex(
            bridge.GitHubReviewBridgeError, "has no current base SHA"
        ):
            bridge.validate_review_admission(
                repository=REPOSITORY,
                binding=binding(),
                review_file="docs/evidence/AUDIT-001/evidence.json",
                runner=runner,
            )

        self.assertFalse(
            [
                command
                for command, _payload in runner.calls
                if "/compare/" in " ".join(command)
            ]
        )

    def test_review_admission_rejects_missing_committed_manifest(self) -> None:
        runner = FakeRunner(manifest_payload={"type": "dir", "sha": "d" * 40})

        with self.assertRaisesRegex(
            bridge.GitHubReviewBridgeError, "not a committed file"
        ):
            bridge.validate_review_admission(
                repository=REPOSITORY,
                binding=binding(),
                review_file="docs/evidence/AUDIT-001/evidence.json",
                runner=runner,
            )

    def test_review_admission_rejects_manifest_unchanged_from_base(self) -> None:
        runner = FakeRunner(
            base_manifest_payload={"type": "file", "sha": "d" * 40}
        )
        with self.assertRaisesRegex(
            bridge.GitHubReviewBridgeError, "unchanged from the exact base"
        ):
            bridge.validate_review_admission(
                repository=REPOSITORY,
                binding=binding(),
                review_file="docs/evidence/AUDIT-001/evidence.json",
                runner=runner,
            )

    def test_review_admission_accepts_manifest_absent_from_base(self) -> None:
        admitted = bridge.validate_review_admission(
            repository=REPOSITORY,
            binding=binding(),
            review_file="docs/evidence/AUDIT-001/evidence.json",
            runner=FakeRunner(base_manifest_missing=True),
        )
        self.assertEqual(admitted.manifest_blob_sha, "d" * 40)

    def test_review_admission_uses_exact_pr_files_when_base_lookup_fails(self) -> None:
        path = "docs/evidence/AUDIT-001/evidence.json"
        admitted = bridge.validate_review_admission(
            repository=REPOSITORY,
            binding=binding(),
            review_file=path,
            runner=FakeRunner(
                base_manifest_error="base contents temporarily unavailable",
                pr_files=[{"filename": path, "sha": "d" * 40, "status": "modified"}],
            ),
        )
        self.assertEqual(admitted.manifest_path, path)

    def test_review_admission_rejects_malformed_base_without_exact_pr_file(self) -> None:
        with self.assertRaisesRegex(
            bridge.GitHubReviewBridgeError, "malformed base contents"
        ):
            bridge.validate_review_admission(
                repository=REPOSITORY,
                binding=binding(),
                review_file="docs/evidence/AUDIT-001/evidence.json",
                runner=FakeRunner(
                    base_manifest_payload={"type": "dir", "sha": "e" * 40}
                ),
            )

    def test_review_admission_rejects_other_pr_file_as_manifest_proof(self) -> None:
        with self.assertRaisesRegex(
            bridge.GitHubReviewBridgeError, "no exact PR-file change evidence"
        ):
            bridge.validate_review_admission(
                repository=REPOSITORY,
                binding=binding(),
                review_file="docs/evidence/AUDIT-001/evidence.json",
                runner=FakeRunner(
                    base_manifest_error="base contents temporarily unavailable",
                    pr_files=[
                        {
                            "filename": "docs/evidence/OTHER/evidence.json",
                            "sha": "d" * 40,
                            "status": "modified",
                        }
                    ],
                ),
            )

    def test_review_admission_rejects_absolute_manifest_path(self) -> None:
        with self.assertRaisesRegex(
            bridge.GitHubReviewBridgeError, "repository-relative REVIEW_FILE"
        ):
            bridge.validate_review_admission(
                repository=REPOSITORY,
                binding=binding(),
                review_file="/docs/evidence/AUDIT-001/evidence.json",
                runner=FakeRunner(),
            )

    def test_review_admission_rejects_non_merge_required_method(self) -> None:
        with self.assertRaisesRegex(
            bridge.GitHubReviewBridgeError, "requires merge method MERGE"
        ):
            bridge.validate_review_admission(
                repository=REPOSITORY,
                binding=binding(),
                review_file="docs/evidence/AUDIT-001/evidence.json",
                required_merge_method="SQUASH",
                runner=FakeRunner(),
            )

    def test_review_admission_rejects_every_armed_auto_merge(self) -> None:
        for method in ("MERGE", "SQUASH"):
            with self.subTest(method=method), self.assertRaisesRegex(
                bridge.GitHubReviewBridgeError, "already has armed auto-merge"
            ):
                bridge.validate_review_admission(
                    repository=REPOSITORY,
                    binding=binding(),
                    review_file="docs/evidence/AUDIT-001/evidence.json",
                    runner=FakeRunner(auto_merge_request={"mergeMethod": method}),
                )

    def test_review_admission_rejects_behind_head(self) -> None:
        with self.assertRaisesRegex(bridge.GitHubReviewBridgeError, "is BEHIND"):
            bridge.validate_review_admission(
                repository=REPOSITORY,
                binding=binding(),
                review_file="docs/evidence/AUDIT-001/evidence.json",
                runner=FakeRunner(merge_state="BEHIND"),
            )

    def test_review_revalidation_rejects_merge_conflict_after_base_advance(self) -> None:
        frozen = bridge.validate_review_admission(
            repository=REPOSITORY,
            binding=binding(),
            review_file="docs/evidence/AUDIT-001/evidence.json",
            runner=FakeRunner(),
        ).as_dict()

        with self.assertRaisesRegex(bridge.GitHubReviewBridgeError, "merge conflicts"):
            bridge.revalidate_review_admission(
                repository=REPOSITORY,
                delivery_binding=frozen,
                runner=FakeRunner(
                    merge_state="DIRTY",
                    base_sha="e" * 40,
                    compare_status="diverged",
                    behind_by=1,
                ),
            )

    def test_review_approval_revalidation_rejects_advanced_base_when_opted_out(self) -> None:
        frozen = bridge.validate_review_admission(
            repository=REPOSITORY,
            binding=binding(),
            review_file="docs/evidence/AUDIT-001/evidence.json",
            runner=FakeRunner(),
        ).as_dict()

        with self.assertRaisesRegex(
            bridge.GitHubReviewBridgeError, "does not contain current base"
        ):
            bridge.revalidate_review_admission(
                repository=REPOSITORY,
                delivery_binding=frozen,
                allow_base_advance=False,
                runner=FakeRunner(
                    base_sha="e" * 40,
                    compare_status="diverged",
                    behind_by=1,
                ),
            )

    def test_review_approval_revalidation_allows_a_linear_base_advance(self) -> None:
        frozen = bridge.validate_review_admission(
            repository=REPOSITORY,
            binding=binding(),
            review_file="docs/evidence/AUDIT-001/evidence.json",
            runner=FakeRunner(),
        ).as_dict()

        current = bridge.revalidate_review_admission(
            repository=REPOSITORY,
            delivery_binding=frozen,
            allow_base_advance=True,
            runner=FakeRunner(
                base_sha="e" * 40,
                compare_status="diverged",
                behind_by=2,
            ),
        )

        self.assertEqual(current.base_sha, "e" * 40)

    def test_operator_acceptance_rejects_a_non_linear_base_advance(self) -> None:
        frozen = bridge.validate_review_admission(
            repository=REPOSITORY,
            binding=binding(),
            review_file="docs/evidence/AUDIT-001/evidence.json",
            runner=FakeRunner(),
        ).as_dict()

        with self.assertRaisesRegex(
            bridge.GitHubReviewBridgeError, "not a linear advance"
        ):
            bridge.revalidate_review_admission(
                repository=REPOSITORY,
                delivery_binding=frozen,
                runner=FakeRunner(
                    base_sha="e" * 40,
                    compare_status="diverged",
                    behind_by=2,
                    base_advance_status="diverged",
                    base_advance_behind_by=1,
                ),
            )

    def test_review_approval_revalidation_rejects_legacy_binding(self) -> None:
        with self.assertRaisesRegex(
            bridge.GitHubReviewBridgeError, "no frozen evidence manifest"
        ):
            bridge.revalidate_review_admission(
                repository=REPOSITORY,
                delivery_binding=binding(),
                runner=FakeRunner(),
            )

    def test_rehabilitate_operator_admission_reconstructs_minimal_binding_without_manifest(self) -> None:
        runner = FakeRunner()
        admission = bridge.rehabilitate_operator_admission(
            repository=REPOSITORY,
            binding=binding(),
            runner=runner,
        )
        self.assertEqual(admission.pr, 4269)
        self.assertEqual(admission.head_sha, HEAD)
        self.assertEqual(admission.head_branch, "task/AUDIT-001")
        self.assertEqual(admission.base, "dev")
        self.assertEqual(admission.base_sha, "c" * 40)
        self.assertEqual(admission.required_merge_method, "MERGE")
        self.assertIsNone(admission.manifest_path)
        self.assertIsNone(admission.manifest_blob_sha)

    def test_rehabilitate_operator_admission_rejects_closed_pr(self) -> None:
        with self.assertRaisesRegex(
            bridge.ReviewBindingMismatch, "closed, expected open"
        ):
            bridge.rehabilitate_operator_admission(
                repository=REPOSITORY,
                binding=binding(),
                runner=FakeRunner(pr_state="CLOSED"),
            )

    def test_rehabilitate_operator_admission_rejects_head_mismatch(self) -> None:
        with self.assertRaisesRegex(
            bridge.ReviewBindingMismatch, "head .* != .*"
        ):
            bridge.rehabilitate_operator_admission(
                repository=REPOSITORY,
                binding=binding(),
                runner=FakeRunner(actual_head="f" * 40),
            )

    def test_rehabilitate_operator_admission_rejects_changed_branch(self) -> None:
        with self.assertRaisesRegex(
            bridge.ReviewBindingMismatch, "branch .* != .*"
        ):
            bridge.rehabilitate_operator_admission(
                repository=REPOSITORY,
                binding=binding(),
                runner=FakeRunner(head_branch="feature/other"),
            )

    def test_revalidate_operator_admission_revalidates_legacy_delivery_without_manifest(self) -> None:
        legacy_binding = {
            "kind": "pull_request",
            "pr": 4269,
            "head_sha": HEAD,
            "head_branch": "task/AUDIT-001",
            "base": "dev",
            "base_sha": "c" * 40,
            "required_merge_method": "MERGE",
        }
        current = bridge.revalidate_operator_admission(
            repository=REPOSITORY,
            delivery_binding=legacy_binding,
            allow_base_advance=True,
            runner=FakeRunner(
                base_sha="e" * 40,
                compare_status="diverged",
                behind_by=2,
            ),
        )
        self.assertEqual(current.base_sha, "e" * 40)
        self.assertIsNone(current.manifest_path)

    def test_review_approval_allows_new_base_already_contained_in_head(self) -> None:
        frozen = bridge.validate_review_admission(
            repository=REPOSITORY,
            binding=binding(),
            review_file="docs/evidence/AUDIT-001/evidence.json",
            runner=FakeRunner(),
        ).as_dict()

        current = bridge.revalidate_review_admission(
            repository=REPOSITORY,
            delivery_binding=frozen,
            runner=FakeRunner(base_sha="e" * 40, compare_status="ahead", behind_by=0),
        )

        self.assertEqual(current.base_sha, "e" * 40)
        self.assertEqual(current.manifest_blob_sha, "d" * 40)

    def test_normal_approve_rejects_pr_already_merged(self) -> None:
        runner = FakeRunner(pr_state="MERGED")
        with self.assertRaisesRegex(bridge.ReviewBindingMismatch, "expected open"):
            bridge.bridge_review_decision(
                repository=REPOSITORY,
                task_id="AUDIT-001",
                actor="Codex2",
                decision="approve",
                message="Merged PR must use explicit reconciliation.",
                binding=binding(),
                runner=runner,
            )

    def test_approve_fails_when_pr_is_closed_unmerged(self) -> None:
        runner = FakeRunner(pr_state="CLOSED")

        with self.assertRaisesRegex(
            bridge.GitHubReviewBridgeError,
            "expected open",
        ):
            bridge.bridge_review_decision(
                repository=REPOSITORY,
                task_id="AUDIT-001",
                actor="Codex2",
                decision="approve",
                message="Abandoned PR.",
                binding=binding(),
                runner=runner,
            )

    def test_approve_dispatches_canonical_review_gate_workflow(self) -> None:
        """SUP-REVIEW-GATE-DISPATCH-RETRIGGER-20260805: pushing the tag alone
        does not satisfy the required check -- GitHub pins that context to
        the workflow's own run identity, not a personal-token status post.
        Approve must explicitly wake the workflow so it re-reads the tag."""

        runner = FakeRunner()
        bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="approve",
            message="Exact-head review passed.",
            binding=binding(),
            runner=runner,
        )

        self.assertEqual(len(runner.dispatches), 1)
        self.assertEqual(
            runner.dispatches[0],
            {
                "ref": "dev",
                "inputs": {"head_ref": "task/AUDIT-001", "head_sha": HEAD},
            },
        )

    def test_operator_acceptance_resolves_execute_plans_workflow_by_name(self) -> None:
        """The frontend repo uses a different workflow filename than Pantheon."""

        runner = FakeRunner(
            workflow_id=342891579,
            workflow_path=".github/workflows/pantheon-canonical-review-gate.yml",
            workflow_name="Pantheon canonical review gate",
            dispatch_requires_delivery_class=True,
        )
        bridge.bridge_operator_acceptance(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Human/Ops",
            message="Use the repository's canonical gate workflow.",
            binding=binding(),
            runner=runner,
        )

        dispatched = [
            command
            for command, _payload in runner.calls
            if "actions/workflows/342891579/dispatches" in " ".join(command)
        ]
        self.assertEqual(len(dispatched), 2)
        self.assertEqual(
            runner.dispatches,
            [
                {
                    "ref": "dev",
                    "inputs": {
                        "head_ref": "task/AUDIT-001",
                        "head_sha": HEAD,
                        "delivery_class": "product",
                    },
                }
            ],
        )

    def test_operator_acceptance_does_not_retry_unknown_required_input(self) -> None:
        runner = FakeRunner(
            dispatch_error="gh: Required input 'unexpected' not provided (HTTP 422)"
        )

        with self.assertRaisesRegex(bridge.GitHubReviewBridgeError, "unexpected"):
            bridge.bridge_operator_acceptance(
                repository=REPOSITORY,
                task_id="AUDIT-001",
                actor="Human/Ops",
                message="Do not guess unknown workflow inputs.",
                binding=binding(),
                runner=runner,
            )

        dispatches = [
            command
            for command, _payload in runner.calls
            if "/actions/workflows/" in " ".join(command)
            and "/dispatches" in " ".join(command)
        ]
        self.assertEqual(len(dispatches), 1)

    def test_reopen_dispatches_canonical_review_gate_workflow(self) -> None:
        runner = FakeRunner()
        bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="reopen",
            message="Matrix row is stale.",
            binding=binding(),
            runner=runner,
        )

        self.assertEqual(len(runner.dispatches), 1)
        self.assertEqual(
            runner.dispatches[0],
            {
                "ref": "dev",
                "inputs": {"head_ref": "task/AUDIT-001", "head_sha": HEAD},
            },
        )

    def test_approve_fails_when_workflow_dispatch_fails(self) -> None:
        """Dispatch failure must be observable (required=True) so callers
        can handle or reconcile partial publication."""

        runner = FakeRunner(dispatch_error="GitHub API rate limited")
        with self.assertRaisesRegex(
            bridge.GitHubReviewBridgeError,
            "GitHub API rate limited",
        ):
            bridge.bridge_review_decision(
                repository=REPOSITORY,
                task_id="AUDIT-001",
                actor="Codex2",
                decision="approve",
                message="Exact-head review passed.",
                binding=binding(),
                runner=runner,
            )

    def test_approve_does_not_post_pat_commit_status(self) -> None:
        runner = FakeRunner(context_required=True)
        runner.statuses.append(
            {
                "id": 77,
                "state": "success",
                "context": bridge.CANONICAL_REVIEW_CONTEXT,
                "target_url": PR_URL,
            }
        )

        result = bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="approve",
            message="Already recorded.",
            binding=binding(),
            runner=runner,
        )

        self.assertIsNone(result.status_id)
        self.assertIsNone(result.status_context)
        status_posts = [
            command
            for command, _payload in runner.calls
            if f"/statuses/{HEAD}" in " ".join(command) and "--method" in command
        ]
        self.assertEqual(status_posts, [])

    def test_approve_deletes_opposing_reopen_tag(self) -> None:
        runner = FakeRunner()
        reopen_nonce = "1" * 32
        approve_nonce = "2" * 32

        bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="reopen",
            message="Reopened head.",
            binding=binding(),
            runner=runner,
            intent_nonce=reopen_nonce,
        )
        reopen_ref = f"refs/tags/{bridge.review_proof_tag_name(decision=bridge.REOPEN, head_sha=HEAD)}"
        self.assertIn(reopen_ref, runner.tag_refs)

        bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="approve",
            message="Approved head.",
            binding=binding(),
            runner=runner,
            intent_nonce=approve_nonce,
        )

        self.assertNotIn(reopen_ref, runner.tag_refs)
        approve_ref = f"refs/tags/{bridge.review_proof_tag_name(decision=bridge.APPROVE, head_sha=HEAD)}"
        self.assertIn(approve_ref, runner.tag_refs)

    def test_reopen_deletes_opposing_approve_and_operator_tags(self) -> None:
        runner = FakeRunner()
        approve_nonce = "1" * 32
        reopen_nonce = "2" * 32

        bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="approve",
            message="Approved head.",
            binding=binding(),
            runner=runner,
            intent_nonce=approve_nonce,
        )
        approve_ref = f"refs/tags/{bridge.review_proof_tag_name(decision=bridge.APPROVE, head_sha=HEAD)}"
        self.assertIn(approve_ref, runner.tag_refs)

        bridge.bridge_operator_acceptance(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Human/Ops",
            message="Operator accepts this head.",
            binding=binding(),
            runner=runner,
        )
        operator_ref = f"refs/tags/{bridge.operator_acceptance_proof_tag_name(head_sha=HEAD)}"
        self.assertIn(operator_ref, runner.tag_refs)

        bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="reopen",
            message="Reopened head.",
            binding=binding(),
            runner=runner,
            intent_nonce=reopen_nonce,
        )

        self.assertNotIn(approve_ref, runner.tag_refs)
        self.assertNotIn(operator_ref, runner.tag_refs)
        reopen_ref = f"refs/tags/{bridge.review_proof_tag_name(decision=bridge.REOPEN, head_sha=HEAD)}"
        self.assertIn(reopen_ref, runner.tag_refs)

    def test_stale_retry_approve_fails_closed_and_preserves_reopen_tag(self) -> None:
        runner = FakeRunner()
        nonce1 = "1" * 32
        nonce2 = "2" * 32
        nonce3 = "3" * 32

        # 1. Initial approval
        bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="approve",
            message="Initial approval.",
            binding=binding(),
            runner=runner,
            intent_nonce=nonce1,
        )
        approve_ref = f"refs/tags/{bridge.review_proof_tag_name(decision=bridge.APPROVE, head_sha=HEAD)}"
        self.assertIn(approve_ref, runner.tag_refs)

        # 2. Reopen supersedes approval
        bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="reopen",
            message="Changes required.",
            binding=binding(),
            runner=runner,
            intent_nonce=nonce2,
        )
        reopen_ref = f"refs/tags/{bridge.review_proof_tag_name(decision=bridge.REOPEN, head_sha=HEAD)}"
        self.assertNotIn(approve_ref, runner.tag_refs)
        self.assertIn(reopen_ref, runner.tag_refs)

        # 3. Stale retry of approval with nonce1 must fail closed and preserve reopen tag
        with self.assertRaisesRegex(
            bridge.GitHubReviewBridgeError,
            "has been superseded by newer review intent",
        ):
            bridge.bridge_review_decision(
                repository=REPOSITORY,
                task_id="AUDIT-001",
                actor="Codex2",
                decision="approve",
                message="Stale retry.",
                binding=binding(),
                runner=runner,
                intent_nonce=nonce1,
            )
        self.assertIn(reopen_ref, runner.tag_refs)
        self.assertNotIn(approve_ref, runner.tag_refs)

        # 4. Genuine reapproval with nonce3 succeeds and deletes reopen tag
        bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="approve",
            message="Genuine reapproval.",
            binding=binding(),
            runner=runner,
            intent_nonce=nonce3,
        )
        self.assertNotIn(reopen_ref, runner.tag_refs)
        self.assertIn(approve_ref, runner.tag_refs)

    def test_opposing_tag_malformed_fails_closed(self) -> None:
        runner = FakeRunner()
        reopen_ref = f"refs/tags/{bridge.review_proof_tag_name(decision=bridge.REOPEN, head_sha=HEAD)}"
        # Lightweight tag without annotated payload
        runner.tag_refs[reopen_ref] = {"ref": reopen_ref, "object": {"sha": HEAD, "type": "commit"}}

        with self.assertRaisesRegex(
            bridge.GitHubReviewBridgeError,
            "cannot delete opposing tag.*tag payload is missing or malformed",
        ):
            bridge.bridge_review_decision(
                repository=REPOSITORY,
                task_id="AUDIT-001",
                actor="Codex2",
                decision="approve",
                message="Approved head.",
                binding=binding(),
                runner=runner,
                intent_nonce="1" * 32,
            )
        self.assertIn(reopen_ref, runner.tag_refs)

    def test_bridge_does_not_approve_when_opposing_ref_payload_is_malformed(self) -> None:
        for malformed in [{}, {"object": {}}, None]:
            with self.subTest(malformed=malformed):
                class MalformedReopenRunner(FakeRunner):
                    def run_json(self, args, **kwargs):
                        if len(args) == 3 and "git/refs/tags/" in args[-1] and "reopen" in args[-1]:
                            return malformed
                        return super().run_json(args, **kwargs)

                runner = MalformedReopenRunner()
                with self.assertRaises(bridge.GitHubReviewBridgeError):
                    bridge.bridge_review_decision(
                        repository=REPOSITORY,
                        task_id="AUDIT-001",
                        actor="Codex2",
                        decision="approve",
                        message="Offline malformed opposing proof probe",
                        binding=binding(),
                        runner=runner,
                        intent_nonce="1" * 32,
                    )

    def test_opposing_tag_mismatched_target_fails_closed(self) -> None:
        runner = FakeRunner()
        reopen_ref = f"refs/tags/{bridge.review_proof_tag_name(decision=bridge.REOPEN, head_sha=HEAD)}"
        other_sha = "b" * 40
        runner.tag_refs[reopen_ref] = {"ref": reopen_ref, "object": {"sha": other_sha, "type": "commit"}}

        with self.assertRaisesRegex(
            bridge.GitHubReviewBridgeError,
            "cannot delete opposing tag.*targets mismatched commit",
        ):
            bridge.bridge_review_decision(
                repository=REPOSITORY,
                task_id="AUDIT-001",
                actor="Codex2",
                decision="approve",
                message="Approved head.",
                binding=binding(),
                runner=runner,
                intent_nonce="1" * 32,
            )
        self.assertIn(reopen_ref, runner.tag_refs)

    def test_opposing_tag_mismatched_task_id_fails_closed(self) -> None:
        runner = FakeRunner()
        # Set up annotated tag with mismatched task_id
        tag_sha = "9" * 40
        reopen_ref = f"refs/tags/{bridge.review_proof_tag_name(decision=bridge.REOPEN, head_sha=HEAD)}"
        runner.tag_refs[reopen_ref] = {"ref": reopen_ref, "object": {"sha": tag_sha, "type": "tag"}}
        runner.tag_objects[tag_sha] = {
            "sha": tag_sha,
            "tag": reopen_ref.removeprefix("refs/tags/"),
            "message": json.dumps({
                "task_id": "OTHER-TASK-999",
                "actor": "Codex2",
                "decision": "reopen",
                "head_sha": HEAD,
                "intent_nonce": "1" * 32,
            }),
            "object": {"sha": HEAD, "type": "commit"},
        }

        with self.assertRaisesRegex(
            bridge.GitHubReviewBridgeError,
            "cannot delete opposing tag.*task_id 'OTHER-TASK-999' != 'AUDIT-001'",
        ):
            bridge.bridge_review_decision(
                repository=REPOSITORY,
                task_id="AUDIT-001",
                actor="Codex2",
                decision="approve",
                message="Approved head.",
                binding=binding(),
                runner=runner,
                intent_nonce="2" * 32,
            )
        self.assertIn(reopen_ref, runner.tag_refs)

    def test_dismissed_stale_approval_retry_cannot_replace_reopen(self) -> None:
        runner = FakeRunner()
        nonce1 = "1" * 32
        nonce2 = "2" * 32

        # 1. Initial approval
        bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="approve",
            message="Initial approval.",
            binding=binding(),
            runner=runner,
            intent_nonce=nonce1,
        )
        # Mark the review as DISMISSED on GitHub
        self.assertEqual(len(runner.reviews), 1)
        runner.reviews[0]["state"] = "DISMISSED"

        # 2. Reopen supersedes approval
        bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="reopen",
            message="Changes required.",
            binding=binding(),
            runner=runner,
            intent_nonce=nonce2,
        )
        reopen_ref = f"refs/tags/{bridge.review_proof_tag_name(decision=bridge.REOPEN, head_sha=HEAD)}"
        self.assertIn(reopen_ref, runner.tag_refs)

        # 3. Retrying the dismissed approval with nonce1 fails closed
        with self.assertRaisesRegex(
            bridge.GitHubReviewBridgeError,
            "has been superseded by newer review intent",
        ):
            bridge.bridge_review_decision(
                repository=REPOSITORY,
                task_id="AUDIT-001",
                actor="Codex2",
                decision="approve",
                message="Stale retry.",
                binding=binding(),
                runner=runner,
                intent_nonce=nonce1,
            )
        self.assertIn(reopen_ref, runner.tag_refs)

    def test_stale_operator_retry_cannot_delete_newer_reopen_proof_tag(self) -> None:
        runner = FakeRunner()
        nonce_op = "1" * 32
        nonce_reopen = "2" * 32

        marker_op = bridge._review_marker(
            task_id="AUDIT-001",
            actor="Human/Ops",
            decision="operator-accept",
            head_sha=HEAD,
            intent_nonce=nonce_op,
        )
        marker_reopen = bridge._review_marker(
            task_id="AUDIT-001",
            actor="Codex2",
            decision="reopen",
            head_sha=HEAD,
            intent_nonce=nonce_reopen,
        )
        # Mock review timeline having operator review then reopen review
        runner.reviews = [
            {
                "id": 1,
                "state": "APPROVED",
                "commit_id": HEAD,
                "body": f"Operator accepted.\n\n{marker_op}",
            },
            {
                "id": 2,
                "state": "CHANGES_REQUESTED",
                "commit_id": HEAD,
                "body": f"Reopened.\n\n{marker_reopen}",
            },
        ]
        # Reopen tag exists
        reopen_ref = f"refs/tags/{bridge.review_proof_tag_name(decision=bridge.REOPEN, head_sha=HEAD)}"
        tag_sha = "8" * 40
        runner.tag_refs[reopen_ref] = {"ref": reopen_ref, "object": {"sha": tag_sha, "type": "tag"}}
        runner.tag_objects[tag_sha] = {
            "sha": tag_sha,
            "tag": reopen_ref.removeprefix("refs/tags/"),
            "message": json.dumps({
                "task_id": "AUDIT-001",
                "actor": "Codex2",
                "decision": "reopen",
                "head_sha": HEAD,
                "intent_nonce": nonce_reopen,
            }),
            "object": {"sha": HEAD, "type": "commit"},
        }

        with self.assertRaisesRegex(
            bridge.GitHubReviewBridgeError,
            "caller operator intent .* is not strictly newer than opposing intent",
        ):
            bridge.bridge_operator_acceptance(
                repository=REPOSITORY,
                task_id="AUDIT-001",
                actor="Human/Ops",
                message="Retry operator acceptance.",
                binding=binding(),
                runner=runner,
                intent_nonce=nonce_op,
            )
        self.assertIn(reopen_ref, runner.tag_refs)

    def test_replay_does_not_reuse_review_with_wrong_actor_or_mismatched_commit_id(self) -> None:
        runner = FakeRunner()
        nonce = "1" * 32
        req_binding = bridge.ReviewBinding.from_mapping(binding())

        marker_a = bridge._review_marker(
            task_id="AUDIT-001",
            actor="ActorA",
            decision="approve",
            head_sha=HEAD,
            intent_nonce=nonce,
        )
        rev1 = bridge._submit_review(
            runner,
            repository=REPOSITORY,
            binding=req_binding,
            body=f"Approval from ActorA.\n\n{marker_a}",
            marker=marker_a,
            decision="approve",
            task_id="AUDIT-001",
            intent_nonce=nonce,
            actor="ActorA",
        )
        self.assertEqual(len(runner.reviews), 1)

        # 1. Replay with ActorA reuses rev1
        rev1_replay = bridge._submit_review(
            runner,
            repository=REPOSITORY,
            binding=req_binding,
            body=f"Approval from ActorA.\n\n{marker_a}",
            marker=marker_a,
            decision="approve",
            task_id="AUDIT-001",
            intent_nonce=nonce,
            actor="ActorA",
        )
        self.assertEqual(len(runner.reviews), 1)
        self.assertEqual(rev1_replay["id"], rev1["id"])

        # 2. Call with same nonce but different actor (ActorB) must NOT reuse ActorA's review
        marker_b = bridge._review_marker(
            task_id="AUDIT-001",
            actor="ActorB",
            decision="approve",
            head_sha=HEAD,
            intent_nonce=nonce,
        )
        rev2 = bridge._submit_review(
            runner,
            repository=REPOSITORY,
            binding=req_binding,
            body=f"Approval from ActorB.\n\n{marker_b}",
            marker=marker_b,
            decision="approve",
            task_id="AUDIT-001",
            intent_nonce=nonce,
            actor="ActorB",
        )
        self.assertEqual(len(runner.reviews), 2)

        # 3. Existing review has mismatched commit_id
        runner.reviews[1]["commit_id"] = "f" * 40
        rev3 = bridge._submit_review(
            runner,
            repository=REPOSITORY,
            binding=req_binding,
            body=f"Approval from ActorB.\n\n{marker_b}",
            marker=marker_b,
            decision="approve",
            task_id="AUDIT-001",
            intent_nonce=nonce,
            actor="ActorB",
        )
        self.assertEqual(len(runner.reviews), 3)

    def test_list_pull_request_files_paginates_across_pages(self) -> None:
        page1 = [
            {"filename": f"file_{i}.py", "sha": "a" * 40, "status": "modified"}
            for i in range(100)
        ]
        page2 = [
            {"filename": "file_100.py", "sha": "b" * 40, "status": "added"},
            {"filename": "file_101.py", "sha": "c" * 40, "status": "modified"},
        ]
        runner = FakeRunner(pr_files_by_page={1: page1, 2: page2})
        files = bridge.list_pull_request_files(
            repository=REPOSITORY,
            pr=4269,
            runner=runner,
            per_page=100,
        )
        self.assertEqual(len(files), 102)
        self.assertEqual(files[0]["filename"], "file_0.py")
        self.assertEqual(files[100]["filename"], "file_100.py")
        self.assertEqual(files[101]["filename"], "file_101.py")
        file_calls = [cmd for cmd, _ in runner.calls if "/pulls/4269/files" in " ".join(cmd)]
        self.assertEqual(len(file_calls), 2)
        self.assertIn("page=1", file_calls[0][-1])
        self.assertIn("page=2", file_calls[1][-1])

    def test_list_pull_request_files_stops_on_partial_page(self) -> None:
        page1 = [
            {"filename": "file_0.py", "sha": "a" * 40, "status": "modified"},
            {"filename": "file_1.py", "sha": "b" * 40, "status": "added"},
        ]
        runner = FakeRunner(pr_files_by_page={1: page1})
        files = bridge.list_pull_request_files(
            repository=REPOSITORY,
            pr=4269,
            runner=runner,
            per_page=100,
        )
        self.assertEqual(len(files), 2)
        file_calls = [cmd for cmd, _ in runner.calls if "/pulls/4269/files" in " ".join(cmd)]
        self.assertEqual(len(file_calls), 1)

    def test_list_pull_request_files_keeps_well_formed_line_counts(self) -> None:
        page1 = [
            {"filename": "a.py", "sha": "a" * 40, "status": "modified", "additions": 7, "deletions": 3},
            {"filename": "b.py", "sha": "b" * 40, "status": "added", "additions": "7", "deletions": -1},
        ]
        files = bridge.list_pull_request_files(
            repository=REPOSITORY, pr=4269, runner=FakeRunner(pr_files_by_page={1: page1})
        )
        self.assertEqual((files[0]["additions"], files[0]["deletions"]), (7, 3))
        self.assertNotIn("additions", files[1])
        self.assertNotIn("deletions", files[1])

    def test_list_pull_request_files_rejects_malformed_response(self) -> None:
        class NonListRunner(FakeRunner):
            def run_json(self, args: Sequence[str], *, payload: Mapping[str, Any] | None = None) -> Any:
                cmd = " ".join(args)
                if "/pulls/4269/files" in cmd:
                    return {"error": "not a list"}
                return super().run_json(args, payload=payload)

        runner = NonListRunner()
        with self.assertRaisesRegex(bridge.GitHubReviewBridgeError, "not an array"):
            bridge.list_pull_request_files(
                repository=REPOSITORY,
                pr=4269,
                runner=runner,
            )

    def test_list_pull_request_files_rejects_missing_or_invalid_fields(self) -> None:
        # Missing filename
        runner1 = FakeRunner(pr_files=[{"sha": "a" * 40, "status": "modified"}])
        with self.assertRaisesRegex(bridge.GitHubReviewBridgeError, "missing filename"):
            bridge.list_pull_request_files(repository=REPOSITORY, pr=4269, runner=runner1)

        # Invalid blob SHA
        runner2 = FakeRunner(pr_files=[{"filename": "test.py", "sha": "short", "status": "modified"}])
        with self.assertRaisesRegex(bridge.GitHubReviewBridgeError, "invalid blob SHA"):
            bridge.list_pull_request_files(repository=REPOSITORY, pr=4269, runner=runner2)

        # Missing status
        runner3 = FakeRunner(pr_files=[{"filename": "test.py", "sha": "a" * 40}])
        with self.assertRaisesRegex(bridge.GitHubReviewBridgeError, "missing status"):
            bridge.list_pull_request_files(repository=REPOSITORY, pr=4269, runner=runner3)

    def test_list_pull_request_files_rejects_unsafe_paths(self) -> None:
        for unsafe in ["/etc/passwd", "../escape.py", "foo/../../bar.py", "foo\\bar.py"]:
            runner = FakeRunner(pr_files=[{"filename": unsafe, "sha": "a" * 40, "status": "added"}])
            with self.assertRaisesRegex(bridge.GitHubReviewBridgeError, "normalized repository-relative path"):
                bridge.list_pull_request_files(repository=REPOSITORY, pr=4269, runner=runner)

    def test_list_pull_request_files_handles_renamed_files_and_rejects_unsafe_previous(self) -> None:
        # Valid rename
        valid_rename = [
            {"filename": "new.py", "previous_filename": "old.py", "sha": "a" * 40, "status": "renamed"}
        ]
        runner = FakeRunner(pr_files=valid_rename)
        files = bridge.list_pull_request_files(repository=REPOSITORY, pr=4269, runner=runner)
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0]["filename"], "new.py")
        self.assertEqual(files[0]["previous_filename"], "old.py")

        # Renamed without previous_filename
        runner_no_prev = FakeRunner(pr_files=[{"filename": "new.py", "sha": "a" * 40, "status": "renamed"}])
        with self.assertRaisesRegex(bridge.GitHubReviewBridgeError, "missing previous_filename"):
            bridge.list_pull_request_files(repository=REPOSITORY, pr=4269, runner=runner_no_prev)

        # Renamed with unsafe previous_filename
        runner_unsafe_prev = FakeRunner(
            pr_files=[{"filename": "new.py", "previous_filename": "../bad.py", "sha": "a" * 40, "status": "renamed"}]
        )
        with self.assertRaisesRegex(bridge.GitHubReviewBridgeError, "normalized repository-relative path"):
            bridge.list_pull_request_files(repository=REPOSITORY, pr=4269, runner=runner_unsafe_prev)

    def test_list_pull_request_files_rejects_cap_overrun(self) -> None:
        pr_files = [
            {"filename": f"f_{i}.py", "sha": "a" * 40, "status": "added"}
            for i in range(10)
        ]
        runner = FakeRunner(pr_files=pr_files)
        with self.assertRaisesRegex(bridge.GitHubReviewBridgeError, "exceeds maximum allowed cap"):
            bridge.list_pull_request_files(
                repository=REPOSITORY,
                pr=4269,
                runner=runner,
                per_page=5,
                max_files=5,
            )

    def test_revalidate_pull_request_snapshot_accepts_matching_and_rejects_drift(self) -> None:
        b = binding()
        runner = FakeRunner(actual_head=HEAD)
        snap = bridge.revalidate_pull_request_snapshot(
            repository=REPOSITORY,
            binding=b,
            runner=runner,
        )
        self.assertEqual(snap["headRefOid"], HEAD)

        # Drift in head SHA
        runner_drift = FakeRunner(actual_head="f" * 40)
        with self.assertRaisesRegex(bridge.ReviewBindingMismatch, "no longer matches reviewed identity"):
            bridge.revalidate_pull_request_snapshot(
                repository=REPOSITORY,
                binding=b,
                runner=runner_drift,
            )

    def test_shared_identity_records_approve_and_reopen_as_comment_review_pushes_tag_and_dispatches_workflow(
        self,
    ) -> None:
        for decision, nonce in (("approve", "1" * 32), ("reopen", "2" * 32)):
            with self.subTest(decision=decision):
                runner = FakeRunner(
                    review_error="Can not approve your own pull request",
                )
                result = bridge.bridge_review_decision(
                    repository=REPOSITORY,
                    task_id="AUDIT-001",
                    actor="Codex2",
                    decision=decision,
                    message=f"Shared identity {decision} decision.",
                    binding=binding(),
                    intent_nonce=nonce,
                    identity="shared",
                    runner=runner,
                )
                self.assertEqual(result.mode, "pull_request_review")
                self.assertEqual(result.decision, decision)
                self.assertEqual(result.github_review_id, 91)
                self.assertEqual(
                    result.review_proof_ref,
                    f"refs/tags/pantheon-review/{decision}/{HEAD}",
                )
                self.assertEqual(len(runner.reviews), 1)
                self.assertEqual(runner.reviews[0]["state"], "COMMENTED")
                self.assertEqual(runner.reviews[0]["commit_id"], HEAD)
                expected_marker = bridge._review_marker(
                    task_id="AUDIT-001",
                    actor="Codex2",
                    decision=decision,
                    head_sha=HEAD,
                    intent_nonce=nonce,
                )
                self.assertIn(expected_marker, runner.reviews[0]["body"])
                review_posts = [
                    payload
                    for cmd, payload in runner.calls
                    if "/pulls/4269/reviews" in " ".join(cmd) and "--method POST" in " ".join(cmd)
                ]
                self.assertEqual(len(review_posts), 1)
                assert review_posts[0] is not None
                self.assertEqual(review_posts[0]["event"], "COMMENT")
                self.assertNotIn(review_posts[0]["event"], ("APPROVE", "REQUEST_CHANGES"))
                self.assertIn(f"refs/tags/pantheon-review/{decision}/{HEAD}", runner.tag_refs)
                self.assertEqual(len(runner.dispatches), 1)
                self.assertEqual(
                    runner.dispatches[0]["inputs"],
                    {"head_ref": "task/AUDIT-001", "head_sha": HEAD},
                )

    def test_shared_identity_intent_ordering_rejects_stale_approve_after_reopen_and_allows_newer_approve(
        self,
    ) -> None:
        runner = FakeRunner(review_error="Can not approve your own pull request")
        nonce1 = "1" * 32
        nonce2 = "2" * 32
        nonce3 = "3" * 32
        approve_ref = f"refs/tags/{bridge.review_proof_tag_name(decision=bridge.APPROVE, head_sha=HEAD)}"
        reopen_ref = f"refs/tags/{bridge.review_proof_tag_name(decision=bridge.REOPEN, head_sha=HEAD)}"

        # 1. Initial approve in shared mode
        bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="approve",
            message="Initial approval.",
            binding=binding(),
            intent_nonce=nonce1,
            identity="shared",
            runner=runner,
        )
        self.assertIn(approve_ref, runner.tag_refs)
        self.assertNotIn(reopen_ref, runner.tag_refs)

        # 2. Reopen in shared mode supersedes initial approval and replaces tag
        bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="reopen",
            message="Reopening after finding regression.",
            binding=binding(),
            intent_nonce=nonce2,
            identity="shared",
            runner=runner,
        )
        self.assertIn(reopen_ref, runner.tag_refs)
        self.assertNotIn(approve_ref, runner.tag_refs)

        # 3. Retried older approve (nonce1) fails closed and keeps reopen tag
        with self.assertRaisesRegex(
            bridge.GitHubReviewBridgeError,
            "has been superseded by newer review intent",
        ):
            bridge.bridge_review_decision(
                repository=REPOSITORY,
                task_id="AUDIT-001",
                actor="Codex2",
                decision="approve",
                message="Stale retry of older approve.",
                binding=binding(),
                intent_nonce=nonce1,
                identity="shared",
                runner=runner,
            )
        self.assertIn(reopen_ref, runner.tag_refs)
        self.assertNotIn(approve_ref, runner.tag_refs)

        # 4. Newer approve (nonce3) replaces the reopen tag
        bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="approve",
            message="Re-approved after fix verification.",
            binding=binding(),
            intent_nonce=nonce3,
            identity="shared",
            runner=runner,
        )
        self.assertIn(approve_ref, runner.tag_refs)
        self.assertNotIn(reopen_ref, runner.tag_refs)
        self.assertTrue(all(rev["state"] == "COMMENTED" for rev in runner.reviews))

    def test_shared_identity_never_posts_commit_status(self) -> None:
        runner = FakeRunner(review_error="Can not approve your own pull request")
        bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="approve",
            message="Shared mode approval.",
            binding=binding(),
            intent_nonce="a" * 32,
            identity="shared",
            runner=runner,
        )
        bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="reopen",
            message="Shared mode reopen.",
            binding=binding(),
            intent_nonce="b" * 32,
            identity="shared",
            runner=runner,
        )
        self.assertEqual(runner.statuses, [])
        status_posts = [
            cmd
            for cmd, _ in runner.calls
            if "/statuses/" in " ".join(cmd) and "--method POST" in " ".join(cmd)
        ]
        self.assertEqual(status_posts, [])

    def test_invalid_identity_fails_closed(self) -> None:
        runner = FakeRunner()
        for bad_identity in ("", "SHARED", "bot", None):
            with self.subTest(identity=bad_identity):
                with self.assertRaisesRegex(
                    bridge.GitHubReviewBridgeError,
                    "GitHub review bridge identity must be one of",
                ):
                    bridge.bridge_review_decision(
                        repository=REPOSITORY,
                        task_id="AUDIT-001",
                        actor="Codex2",
                        decision="approve",
                        message="Invalid identity.",
                        binding=binding(),
                        identity=bad_identity,  # type: ignore[arg-type]
                        runner=runner,
                    )


class FullCiDispatchAfterApprovalTests(unittest.TestCase):
    """Verify full Branch CI Gate is dispatched once per (PR, head) with tri-state safety."""

    class _FullCiFakeRunner(FakeRunner):
        def __init__(
            self,
            *,
            include_branch_ci: bool = True,
            branch_ci_dispatch_error: str = "",
            branch_ci_runs_query_error: str = "",
            initial_branch_ci_runs: list[dict[str, Any]] | None = None,
        ) -> None:
            super().__init__()
            self.include_branch_ci = include_branch_ci
            self.branch_ci_dispatch_error = branch_ci_dispatch_error
            self.branch_ci_runs_query_error = branch_ci_runs_query_error
            self.branch_ci_dispatches: list[dict[str, Any]] = []
            self.branch_ci_runs: list[dict[str, Any]] = list(initial_branch_ci_runs or [])
            self.branch_ci_workflow_id = 999111222
            self._next_run_id = 5000

        def run_json(self, args: Sequence[str], *, payload: Mapping[str, Any] | None = None) -> Any:
            joined = " ".join(str(arg) for arg in args)
            if joined == f"gh api repos/{REPOSITORY}/actions/workflows?per_page=100":
                workflows = [
                    {
                        "id": self.workflow_id,
                        "name": self.workflow_name,
                        "path": self.workflow_path,
                        "state": "active",
                    }
                ]
                if self.include_branch_ci:
                    workflows.append(
                        {
                            "id": self.branch_ci_workflow_id,
                            "name": "Branch CI Gate",
                            "path": ".github/workflows/branch-ci.yml",
                            "state": "active",
                        }
                    )
                return {"total_count": len(workflows), "workflows": workflows}
            if (
                f"repos/{REPOSITORY}/actions/workflows/{self.branch_ci_workflow_id}/runs" in joined
                or f"repos/{REPOSITORY}/actions/runs?" in joined
            ):
                if self.branch_ci_runs_query_error:
                    raise bridge.GitHubReviewBridgeError(self.branch_ci_runs_query_error)
                return {"workflow_runs": list(self.branch_ci_runs)}
            if f"repos/{REPOSITORY}/actions/workflows/{self.branch_ci_workflow_id}/dispatches" in joined:
                if self.branch_ci_dispatch_error:
                    raise bridge.GitHubReviewBridgeError(self.branch_ci_dispatch_error)
                assert payload is not None
                self.branch_ci_dispatches.append(dict(payload))
                inputs = payload.get("inputs") or {}
                self._next_run_id += 1
                self.branch_ci_runs.append(
                    {
                        "id": self._next_run_id,
                        "head_sha": inputs.get("expected_head_sha"),
                        "head_branch": payload.get("ref"),
                        "display_title": (
                            f"Branch CI Gate PR#{inputs.get('pr_number')} "
                            f"{inputs.get('expected_head_sha')}"
                        ),
                        "status": "queued",
                        "conclusion": None,
                        "created_at": bridge._utc_now(),
                    }
                )
                return None
            return super().run_json(args, payload=payload)

    def test_approve_dispatches_branch_ci_on_exact_head_branch(self) -> None:
        runner = self._FullCiFakeRunner()
        result = bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="approve",
            message="Approved fast checks.",
            binding=binding(),
            runner=runner,
        )
        self.assertTrue(result.full_ci_dispatched)
        self.assertEqual(result.full_ci_dispatch_error, "")
        self.assertEqual(
            runner.branch_ci_dispatches,
            [
                {
                    "ref": "task/AUDIT-001",
                    "inputs": {
                        "expected_head_sha": HEAD,
                        "pr_number": "4269",
                        "base_ref": "dev",
                    },
                }
            ],
        )

    def test_approve_replay_same_binding_and_intent_dispatches_only_once(self) -> None:
        runner = self._FullCiFakeRunner()
        intent_nonce = "a" * 32
        first = bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="approve",
            message="Approved fast checks.",
            binding=binding(),
            intent_nonce=intent_nonce,
            runner=runner,
        )
        second = bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="approve",
            message="Approved fast checks.",
            binding=binding(),
            intent_nonce=intent_nonce,
            runner=runner,
        )
        self.assertTrue(first.full_ci_dispatched)
        self.assertTrue(second.full_ci_dispatched)
        self.assertEqual(len(runner.reviews), 1)
        self.assertEqual(len(runner.branch_ci_dispatches), 1)

    def test_operator_accept_replay_dispatches_only_once(self) -> None:
        runner = self._FullCiFakeRunner()
        intent_nonce = "b" * 32
        first = bridge.bridge_operator_acceptance(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Human/Ops",
            message="Operator accepted exact head.",
            binding=binding(),
            intent_nonce=intent_nonce,
            runner=runner,
        )
        second = bridge.bridge_operator_acceptance(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Human/Ops",
            message="Operator accepted exact head.",
            binding=binding(),
            intent_nonce=intent_nonce,
            runner=runner,
        )
        self.assertTrue(first.get("full_ci_dispatched"))
        self.assertTrue(second.get("full_ci_dispatched"))
        self.assertEqual(len(runner.branch_ci_dispatches), 1)

    def test_dedup_is_scoped_by_pr_number_and_head_sha(self) -> None:
        runner = self._FullCiFakeRunner(
            initial_branch_ci_runs=[
                {
                    "id": 4999,
                    "head_sha": HEAD,
                    "head_branch": "task/AUDIT-001",
                    "display_title": f"Branch CI Gate PR#4269 {HEAD}",
                    "status": "queued",
                    "conclusion": None,
                    "created_at": bridge._utc_now(),
                }
            ]
        )
        same_pr = bridge.dispatch_branch_ci_if_needed(
            runner,
            repository=REPOSITORY,
            binding={**binding(), "pr": 4269},
        )
        self.assertEqual(same_pr.status, "dispatched")
        self.assertTrue(same_pr.dispatched)
        self.assertEqual(len(runner.branch_ci_dispatches), 0)

        other_pr = bridge.dispatch_branch_ci_if_needed(
            runner,
            repository=REPOSITORY,
            binding={**binding(), "pr": 4270},
        )
        self.assertEqual(other_pr.status, "dispatched_now")
        self.assertTrue(other_pr.dispatched)
        self.assertEqual(len(runner.branch_ci_dispatches), 1)
        self.assertEqual(runner.branch_ci_dispatches[0]["inputs"]["pr_number"], "4270")

    def test_runs_query_failure_is_unknown_and_never_dispatches(self) -> None:
        runner = self._FullCiFakeRunner(branch_ci_runs_query_error="HTTP 503 Service Unavailable")
        result = bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="approve",
            message="Approved.",
            binding=binding(),
            runner=runner,
        )
        self.assertFalse(result.full_ci_dispatched)
        self.assertIn("HTTP 503", result.full_ci_dispatch_error)
        self.assertEqual(runner.branch_ci_dispatches, [])
        self.assertIn(f"refs/tags/pantheon-review/approve/{HEAD}", runner.tag_refs)

    def test_reopen_never_dispatches_full_branch_ci(self) -> None:
        runner = self._FullCiFakeRunner()
        result = bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="reopen",
            message="Needs changes.",
            binding=binding(),
            runner=runner,
        )
        self.assertIsNone(result.full_ci_dispatched)
        self.assertEqual(runner.branch_ci_dispatches, [])

    def test_operator_accept_dispatches_branch_ci(self) -> None:
        runner = self._FullCiFakeRunner()
        result = bridge.bridge_operator_acceptance(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Human/Ops",
            message="Operator accepted exact head.",
            binding=binding(),
            runner=runner,
        )
        self.assertTrue(result.get("full_ci_dispatched"))
        self.assertEqual(len(runner.branch_ci_dispatches), 1)

    def test_branch_ci_dispatch_failure_is_visible_and_retries_cleanly(self) -> None:
        runner = self._FullCiFakeRunner(branch_ci_dispatch_error="HTTP 503 Service Unavailable")
        result = bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="approve",
            message="Approved.",
            binding=binding(),
            runner=runner,
        )
        self.assertFalse(result.full_ci_dispatched)
        self.assertIn("HTTP 503", result.full_ci_dispatch_error)
        self.assertIn(f"refs/tags/pantheon-review/approve/{HEAD}", runner.tag_refs)
        self.assertEqual(runner.branch_ci_runs, [])

        # Once the transient dispatch error clears, retry sees not_dispatched and posts once.
        runner.branch_ci_dispatch_error = ""
        retry = bridge.dispatch_branch_ci_if_needed(
            runner,
            repository=REPOSITORY,
            binding=binding(),
        )
        self.assertEqual(retry.status, "dispatched_now")
        self.assertTrue(retry.dispatched)
        self.assertEqual(len(runner.branch_ci_dispatches), 1)

    def test_replayed_approval_never_reruns_a_finished_full_ci(self) -> None:
        from datetime import datetime, timedelta, timezone

        runner = self._FullCiFakeRunner()
        kwargs = dict(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="approve",
            message="Approved.",
            binding=binding(),
            intent_nonce="a" * 32,
            runner=runner,
        )
        bridge.bridge_review_decision(**kwargs)
        self.assertEqual(len(runner.branch_ci_dispatches), 1)
        for conclusion in ("failure", "cancelled", "startup_failure", "stale"):
            for minutes in (30, 1440):
                stamp = (
                    datetime.now(timezone.utc) - timedelta(minutes=minutes)
                ).isoformat()
                runner.branch_ci_runs[0].update(
                    status="completed",
                    conclusion=conclusion,
                    created_at=stamp,
                    updated_at=stamp,
                )
                with self.subTest(conclusion, minutes=minutes):
                    replay = bridge.bridge_review_decision(**kwargs)
                    self.assertTrue(replay.full_ci_dispatched)
                    self.assertEqual(len(runner.branch_ci_dispatches), 1)

    def test_dispatch_full_ci_cli_dedups_repeated_labeled_and_reports_errors(self) -> None:
        import io
        import contextlib
        from unittest import mock

        runner = self._FullCiFakeRunner()
        argv = [
            "dispatch-full-ci",
            "--repository",
            REPOSITORY,
            "--pr",
            "4269",
            "--head-sha",
            HEAD,
            "--head-branch",
            "task/AUDIT-001",
            "--base",
            "dev",
        ]
        with mock.patch.object(bridge, "GhJsonRunner", return_value=runner):
            buf1 = io.StringIO()
            with contextlib.redirect_stdout(buf1):
                rc1 = bridge.main(argv)
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = bridge.main(argv)
        self.assertEqual(rc1, 0)
        self.assertEqual(rc2, 0)
        self.assertEqual(json.loads(buf1.getvalue())["status"], "dispatched_now")
        self.assertEqual(json.loads(buf2.getvalue())["status"], "dispatched")
        self.assertEqual(len(runner.branch_ci_dispatches), 1)

        err_runner = self._FullCiFakeRunner(branch_ci_runs_query_error="HTTP 502")
        with mock.patch.object(bridge, "GhJsonRunner", return_value=err_runner):
            buf3 = io.StringIO()
            stderr3 = io.StringIO()
            with contextlib.redirect_stdout(buf3), contextlib.redirect_stderr(stderr3):
                rc3 = bridge.main(argv)
        self.assertEqual(rc3, 1)
        self.assertEqual(json.loads(buf3.getvalue())["status"], "unknown")
        self.assertEqual(err_runner.branch_ci_dispatches, [])

        post_err_runner = self._FullCiFakeRunner(branch_ci_dispatch_error="HTTP 500")
        with mock.patch.object(bridge, "GhJsonRunner", return_value=post_err_runner):
            buf4 = io.StringIO()
            stderr4 = io.StringIO()
            with contextlib.redirect_stdout(buf4), contextlib.redirect_stderr(stderr4):
                rc4 = bridge.main(argv)
        self.assertEqual(rc4, 1)
        self.assertEqual(json.loads(buf4.getvalue())["status"], "dispatch_failed")

    def test_absent_branch_ci_workflow_is_skipped_cleanly(self) -> None:
        runner = self._FullCiFakeRunner(include_branch_ci=False)
        result = bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="approve",
            message="Approved.",
            binding=binding(),
            runner=runner,
        )
        self.assertIsNone(result.full_ci_dispatched)
        self.assertEqual(result.full_ci_dispatch_error, "")
        self.assertEqual(runner.branch_ci_dispatches, [])

    def test_manual_active_run_dedups_at_and_beyond_90_minutes_on_approve(self) -> None:
        from datetime import datetime, timedelta, timezone

        now = 1_800_000_000.0
        for status in ("queued", "pending", "in_progress", "requested", "waiting"):
            for age_minutes in (89, 90, 100, 170):
                with self.subTest(status=status, age_minutes=age_minutes):
                    created_at = (
                        datetime.fromtimestamp(now, tz=timezone.utc)
                        - timedelta(minutes=age_minutes)
                    ).isoformat().replace("+00:00", "Z")
                    runner = self._FullCiFakeRunner(
                        initial_branch_ci_runs=[
                            {
                                "id": 6000 + age_minutes,
                                "head_sha": HEAD,
                                "head_branch": "task/AUDIT-001",
                                "display_title": f"Branch CI Gate PR#4269 {HEAD}",
                                "status": status,
                                "conclusion": None,
                                "created_at": created_at,
                            }
                        ]
                    )
                    state = bridge.inspect_branch_ci_dispatch_state(
                        runner,
                        repository=REPOSITORY,
                        binding=binding(),
                        now=now,
                    )
                    self.assertEqual(state.status, "dispatched")
                    result = bridge.bridge_review_decision(
                        repository=REPOSITORY,
                        task_id="AUDIT-001",
                        actor="Codex2",
                        decision="approve",
                        message="Approved.",
                        binding=binding(),
                        runner=runner,
                    )
                    self.assertTrue(result.full_ci_dispatched)
                    self.assertEqual(result.full_ci_dispatch_error, "")
                    self.assertEqual(runner.branch_ci_dispatches, [])

    def test_approve_operator_accept_and_labeled_replays_dedup_beyond_90_minutes(self) -> None:
        import contextlib
        import io
        from datetime import datetime, timedelta, timezone
        from unittest import mock

        for age_minutes in (100, 170):
            for status in ("queued", "in_progress"):
                with self.subTest(age_minutes=age_minutes, status=status):
                    old_ts = (
                        datetime.now(timezone.utc) - timedelta(minutes=age_minutes)
                    ).isoformat().replace("+00:00", "Z")
                    runner = self._FullCiFakeRunner(
                        initial_branch_ci_runs=[
                            {
                                "id": 7000 + age_minutes,
                                "head_sha": HEAD,
                                "head_branch": "task/AUDIT-001",
                                "display_title": f"Branch CI Gate PR#4269 {HEAD}",
                                "status": status,
                                "conclusion": None,
                                "created_at": old_ts,
                            }
                        ]
                    )
                    approve_nonce = "c" * 32
                    first_approve = bridge.bridge_review_decision(
                        repository=REPOSITORY,
                        task_id="AUDIT-001",
                        actor="Codex2",
                        decision="approve",
                        message="Approved.",
                        binding=binding(),
                        intent_nonce=approve_nonce,
                        runner=runner,
                    )
                    second_approve = bridge.bridge_review_decision(
                        repository=REPOSITORY,
                        task_id="AUDIT-001",
                        actor="Codex2",
                        decision="approve",
                        message="Approved.",
                        binding=binding(),
                        intent_nonce=approve_nonce,
                        runner=runner,
                    )
                    self.assertTrue(first_approve.full_ci_dispatched)
                    self.assertTrue(second_approve.full_ci_dispatched)
                    self.assertEqual(runner.branch_ci_dispatches, [])

                    op_nonce = "d" * 32
                    first_op = bridge.bridge_operator_acceptance(
                        repository=REPOSITORY,
                        task_id="AUDIT-001",
                        actor="Human/Ops",
                        message="Accepted.",
                        binding=binding(),
                        intent_nonce=op_nonce,
                        runner=runner,
                    )
                    second_op = bridge.bridge_operator_acceptance(
                        repository=REPOSITORY,
                        task_id="AUDIT-001",
                        actor="Human/Ops",
                        message="Accepted.",
                        binding=binding(),
                        intent_nonce=op_nonce,
                        runner=runner,
                    )
                    self.assertTrue(first_op.get("full_ci_dispatched"))
                    self.assertTrue(second_op.get("full_ci_dispatched"))
                    self.assertEqual(runner.branch_ci_dispatches, [])

                    argv = [
                        "dispatch-full-ci",
                        "--repository",
                        REPOSITORY,
                        "--pr",
                        "4269",
                        "--head-sha",
                        HEAD,
                        "--head-branch",
                        "task/AUDIT-001",
                        "--base",
                        "dev",
                    ]
                    with mock.patch.object(bridge, "GhJsonRunner", return_value=runner):
                        buf = io.StringIO()
                        with contextlib.redirect_stdout(buf):
                            rc = bridge.main(argv)
                    self.assertEqual(rc, 0)
                    self.assertEqual(json.loads(buf.getvalue())["status"], "dispatched")
                    self.assertEqual(runner.branch_ci_dispatches, [])

        # Dispatch once, then backdate the resulting queued run past 100m and 170m.
        fresh_runner = self._FullCiFakeRunner()
        initial = bridge.dispatch_branch_ci_if_needed(
            fresh_runner, repository=REPOSITORY, binding=binding()
        )
        self.assertEqual(initial.status, "dispatched_now")
        self.assertEqual(len(fresh_runner.branch_ci_dispatches), 1)
        for age_minutes in (100, 170):
            fresh_runner.branch_ci_runs[0]["created_at"] = (
                datetime.now(timezone.utc) - timedelta(minutes=age_minutes)
            ).isoformat().replace("+00:00", "Z")
            replay = bridge.dispatch_branch_ci_if_needed(
                fresh_runner, repository=REPOSITORY, binding=binding()
            )
            self.assertEqual(replay.status, "dispatched")
            self.assertEqual(len(fresh_runner.branch_ci_dispatches), 1)

    def test_unconfirmed_or_non_terminal_run_status_is_unknown_and_terminal_failure_retries(
        self,
    ) -> None:
        from datetime import datetime, timedelta, timezone

        now = 1_800_000_000.0

        def ts(age_minutes: int) -> str:
            return (
                datetime.fromtimestamp(now, tz=timezone.utc)
                - timedelta(minutes=age_minutes)
            ).isoformat().replace("+00:00", "Z")

        # Unconfirmed/non-terminal run states and missing terminal timestamps fail closed as unknown.
        unknown_runs = [
            ("empty_status", {"status": "", "conclusion": None, "created_at": ts(120)}),
            ("action_required_status", {"status": "action_required", "conclusion": None, "created_at": ts(120)}),
            ("completed_empty_conclusion", {"status": "completed", "conclusion": "", "created_at": ts(120)}),
            ("completed_neutral_conclusion", {"status": "completed", "conclusion": "neutral", "created_at": ts(120)}),
            ("completed_failure_no_timestamps", {"status": "completed", "conclusion": "failure"}),
        ]
        for label, extra in unknown_runs:
            with self.subTest(case=label):
                runner = self._FullCiFakeRunner(
                    initial_branch_ci_runs=[
                        {
                            "id": 8001,
                            "head_sha": HEAD,
                            "head_branch": "task/AUDIT-001",
                            "display_title": f"Branch CI Gate PR#4269 {HEAD}",
                            **extra,
                        }
                    ]
                )
                state = bridge.inspect_branch_ci_dispatch_state(
                    runner, repository=REPOSITORY, binding=binding(), now=now
                )
                self.assertEqual(state.status, "unknown")
                outcome = bridge.dispatch_branch_ci_if_needed(
                    runner, repository=REPOSITORY, binding=binding(), now=now
                )
                self.assertEqual(outcome.status, "unknown")
                self.assertFalse(outcome.dispatched)
                self.assertEqual(runner.branch_ci_dispatches, [])

        # Truncated runs list (total_count > len(workflow_runs)) fails closed as unknown.
        class _TruncatedRunner(self._FullCiFakeRunner):
            def run_json(self, args: Sequence[str], *, payload: Mapping[str, Any] | None = None) -> Any:
                joined = " ".join(str(arg) for arg in args)
                if f"repos/{REPOSITORY}/actions/workflows/{self.branch_ci_workflow_id}/runs" in joined:
                    return {"total_count": 150, "workflow_runs": list(self.branch_ci_runs)}
                return super().run_json(args, payload=payload)

        truncated_runner = _TruncatedRunner()
        truncated_state = bridge.inspect_branch_ci_dispatch_state(
            truncated_runner, repository=REPOSITORY, binding=binding(), now=now
        )
        self.assertEqual(truncated_state.status, "unknown")
        self.assertIn("150", truncated_state.detail)
        self.assertEqual(truncated_runner.branch_ci_dispatches, [])

        # If one run is unconfirmed/failed AND another matching run is in_progress (170m old), dispatched wins.
        mixed_runner = self._FullCiFakeRunner(
            initial_branch_ci_runs=[
                {
                    "id": 8010,
                    "head_sha": HEAD,
                    "head_branch": "task/AUDIT-001",
                    "display_title": f"Branch CI Gate PR#4269 {HEAD}",
                    "status": "completed",
                    "conclusion": "failure",
                    "created_at": ts(200),
                    "updated_at": ts(190),
                },
                {
                    "id": 8011,
                    "head_sha": HEAD,
                    "head_branch": "task/AUDIT-001",
                    "display_title": f"Branch CI Gate PR#4269 {HEAD}",
                    "status": "action_required",
                    "conclusion": None,
                    "created_at": ts(180),
                },
                {
                    "id": 8012,
                    "head_sha": HEAD,
                    "head_branch": "task/AUDIT-001",
                    "display_title": f"Branch CI Gate PR#4269 {HEAD}",
                    "status": "in_progress",
                    "conclusion": None,
                    "created_at": ts(170),
                },
            ]
        )
        mixed_state = bridge.inspect_branch_ci_dispatch_state(
            mixed_runner, repository=REPOSITORY, binding=binding(), now=now
        )
        self.assertEqual(mixed_state.status, "dispatched")
        self.assertEqual(mixed_state.run_id, 8012)

        # Confirmed terminal failure inside cooldown (updated_at=2m ago even if created_at=120m ago) -> dispatched.
        cooldown_runner = self._FullCiFakeRunner(
            initial_branch_ci_runs=[
                {
                    "id": 8020,
                    "head_sha": HEAD,
                    "head_branch": "task/AUDIT-001",
                    "display_title": f"Branch CI Gate PR#4269 {HEAD}",
                    "status": "completed",
                    "conclusion": "failure",
                    "created_at": ts(120),
                    "updated_at": ts(2),
                }
            ]
        )
        self.assertEqual(
            bridge.inspect_branch_ci_dispatch_state(
                cooldown_runner, repository=REPOSITORY, binding=binding(), now=now
            ).status,
            "dispatched",
        )
        self.assertEqual(cooldown_runner.branch_ci_dispatches, [])

        # Confirmed terminal retryable conclusions past cooldown (>10m) -> not_dispatched, retry POSTs once.
        for conclusion in ("failure", "cancelled", "timed_out", "startup_failure", "stale"):
            with self.subTest(conclusion=conclusion):
                retry_runner = self._FullCiFakeRunner(
                    initial_branch_ci_runs=[
                        {
                            "id": 8030,
                            "head_sha": HEAD,
                            "head_branch": "task/AUDIT-001",
                            "display_title": f"Branch CI Gate PR#4269 {HEAD}",
                            "status": "completed",
                            "conclusion": conclusion,
                            "created_at": ts(120),
                            "updated_at": ts(15),
                        }
                    ]
                )
                self.assertEqual(
                    bridge.inspect_branch_ci_dispatch_state(
                        retry_runner, repository=REPOSITORY, binding=binding(), now=now
                    ).status,
                    "not_dispatched",
                )
                replay = bridge.dispatch_branch_ci_if_needed(
                    retry_runner, repository=REPOSITORY, binding=binding(), now=now
                )
                self.assertEqual(replay.status, "dispatched")
                self.assertEqual(retry_runner.branch_ci_dispatches, [])
                retry = bridge.dispatch_branch_ci_if_needed(
                    retry_runner,
                    repository=REPOSITORY,
                    binding=binding(),
                    now=now,
                    recover=True,
                )
                self.assertEqual(retry.status, "dispatched_now")
                self.assertEqual(len(retry_runner.branch_ci_dispatches), 1)

    def test_pr_head_matching_rejects_non_dispatch_missing_pr_and_other_pr_runs(self) -> None:
        now = 1_800_000_000.0
        ts = lambda age_m: (
            __import__("datetime").datetime.fromtimestamp(now - age_m * 60, tz=__import__("datetime").timezone.utc)
            .isoformat()
            .replace("+00:00", "Z")
        )
        non_matching_runs = [
            (
                "push_with_pr_title",
                {
                    "id": 9101,
                    "event": "push",
                    "head_sha": HEAD,
                    "head_branch": "task/AUDIT-001",
                    "display_title": f"Branch CI Gate PR#4269 {HEAD}",
                    "status": "completed",
                    "conclusion": "success",
                    "created_at": ts(30),
                    "updated_at": ts(10),
                },
            ),
            (
                "push_without_pr_title",
                {
                    "id": 9102,
                    "event": "push",
                    "head_sha": HEAD,
                    "head_branch": "task/AUDIT-001",
                    "display_title": "Branch CI Gate",
                    "status": "completed",
                    "conclusion": "success",
                    "created_at": ts(30),
                    "updated_at": ts(10),
                },
            ),
            (
                "pull_request_event",
                {
                    "id": 9103,
                    "event": "pull_request",
                    "head_sha": HEAD,
                    "head_branch": "task/AUDIT-001",
                    "display_title": f"Branch CI Gate PR#4269 {HEAD}",
                    "status": "completed",
                    "conclusion": "success",
                    "created_at": ts(30),
                    "updated_at": ts(10),
                },
            ),
            (
                "dispatch_missing_pr_number",
                {
                    "id": 9104,
                    "event": "workflow_dispatch",
                    "head_sha": HEAD,
                    "head_branch": "task/AUDIT-001",
                    "display_title": f"Branch CI Gate {HEAD}",
                    "status": "completed",
                    "conclusion": "success",
                    "created_at": ts(30),
                    "updated_at": ts(10),
                },
            ),
            (
                "dispatch_other_pr_same_sha",
                {
                    "id": 9105,
                    "event": "workflow_dispatch",
                    "head_sha": HEAD,
                    "head_branch": "task/AUDIT-001",
                    "display_title": f"Branch CI Gate PR#8888 {HEAD}",
                    "status": "completed",
                    "conclusion": "success",
                    "created_at": ts(30),
                    "updated_at": ts(10),
                },
            ),
            (
                "dispatch_mismatched_title_sha",
                {
                    "id": 9106,
                    "event": "workflow_dispatch",
                    "head_sha": HEAD,
                    "head_branch": "task/AUDIT-001",
                    "display_title": f"Branch CI Gate PR#4269 {'b' * 40}",
                    "status": "completed",
                    "conclusion": "success",
                    "created_at": ts(30),
                    "updated_at": ts(10),
                },
            ),
        ]
        for label, run_payload in non_matching_runs:
            with self.subTest(case=label):
                runner = self._FullCiFakeRunner(initial_branch_ci_runs=[run_payload])
                state = bridge.inspect_branch_ci_dispatch_state(
                    runner, repository=REPOSITORY, binding=binding(), now=now
                )
                self.assertEqual(state.status, "not_dispatched")
                self.assertFalse(state.is_succeeded)

        # Positive control: exact PR# + SHA + workflow_dispatch matches and reports is_succeeded.
        ok_runner = self._FullCiFakeRunner(
            initial_branch_ci_runs=[
                {
                    "id": 9107,
                    "event": "workflow_dispatch",
                    "head_sha": HEAD,
                    "head_branch": "task/AUDIT-001",
                    "display_title": f"Branch CI Gate PR#4269 {HEAD}",
                    "status": "completed",
                    "conclusion": "success",
                    "created_at": ts(30),
                    "updated_at": ts(10),
                }
            ]
        )
        ok_state = bridge.inspect_branch_ci_dispatch_state(
            ok_runner, repository=REPOSITORY, binding=binding(), now=now
        )
        self.assertEqual(ok_state.status, "dispatched")
        self.assertTrue(ok_state.is_succeeded)
        self.assertEqual(ok_state.run_status, "completed")
        self.assertEqual(ok_state.run_conclusion, "success")

    def test_is_succeeded_and_multi_run_recency_ordering(self) -> None:
        from datetime import datetime, timedelta, timezone

        now = 1_800_000_000.0

        def ts(age_minutes: int) -> str:
            return (
                datetime.fromtimestamp(now, tz=timezone.utc)
                - timedelta(minutes=age_minutes)
            ).isoformat().replace("+00:00", "Z")

        def mk_run(run_id: int, status: str, conclusion: str | None, age_m: int) -> dict[str, Any]:
            return {
                "id": run_id,
                "event": "workflow_dispatch",
                "head_sha": HEAD,
                "head_branch": "task/AUDIT-001",
                "display_title": f"Branch CI Gate PR#4269 {HEAD}",
                "status": status,
                "conclusion": conclusion,
                "created_at": ts(age_m + 5),
                "updated_at": ts(age_m),
            }

        # Queued / in_progress -> dispatched but NOT succeeded.
        for active_status in ("queued", "in_progress"):
            with self.subTest(active=active_status):
                st = bridge.inspect_branch_ci_dispatch_state(
                    self._FullCiFakeRunner(
                        initial_branch_ci_runs=[mk_run(1, active_status, None, 2)]
                    ),
                    repository=REPOSITORY,
                    binding=binding(),
                    now=now,
                )
                self.assertEqual(st.status, "dispatched")
                self.assertFalse(st.is_succeeded)
                self.assertEqual(st.run_status, active_status)

        # Older failure + newer success -> is_succeeded=True.
        st_recovered = bridge.inspect_branch_ci_dispatch_state(
            self._FullCiFakeRunner(
                initial_branch_ci_runs=[
                    mk_run(10, "completed", "failure", 60),
                    mk_run(11, "completed", "success", 10),
                ]
            ),
            repository=REPOSITORY,
            binding=binding(),
            now=now,
        )
        self.assertTrue(st_recovered.is_succeeded)
        self.assertEqual(st_recovered.run_id, 11)

        # Older success + newer failure inside cooldown -> dispatched, NOT succeeded.
        st_regressed_recent = bridge.inspect_branch_ci_dispatch_state(
            self._FullCiFakeRunner(
                initial_branch_ci_runs=[
                    mk_run(20, "completed", "success", 60),
                    mk_run(21, "completed", "failure", 2),
                ]
            ),
            repository=REPOSITORY,
            binding=binding(),
            now=now,
        )
        self.assertEqual(st_regressed_recent.status, "dispatched")
        self.assertFalse(st_regressed_recent.is_succeeded)
        self.assertEqual(st_regressed_recent.run_conclusion, "failure")
        self.assertEqual(st_regressed_recent.run_id, 21)

        # Older success + newer failure past cooldown -> not_dispatched, run_conclusion=failure.
        st_regressed_old = bridge.inspect_branch_ci_dispatch_state(
            self._FullCiFakeRunner(
                initial_branch_ci_runs=[
                    mk_run(30, "completed", "success", 90),
                    mk_run(31, "completed", "failure", 20),
                ]
            ),
            repository=REPOSITORY,
            binding=binding(),
            now=now,
        )
        self.assertEqual(st_regressed_old.status, "not_dispatched")
        self.assertFalse(st_regressed_old.is_succeeded)
        self.assertEqual(st_regressed_old.run_conclusion, "failure")
        self.assertEqual(st_regressed_old.run_id, 31)

        # Older success + newer in_progress -> dispatched, NOT succeeded.
        st_rerun_active = bridge.inspect_branch_ci_dispatch_state(
            self._FullCiFakeRunner(
                initial_branch_ci_runs=[
                    mk_run(40, "completed", "success", 60),
                    mk_run(41, "in_progress", None, 1),
                ]
            ),
            repository=REPOSITORY,
            binding=binding(),
            now=now,
        )
        self.assertEqual(st_rerun_active.status, "dispatched")
        self.assertFalse(st_rerun_active.is_succeeded)
        self.assertEqual(st_rerun_active.run_id, 41)

        # Older success + newer action_required -> unknown, NOT succeeded.
        st_rerun_unknown = bridge.inspect_branch_ci_dispatch_state(
            self._FullCiFakeRunner(
                initial_branch_ci_runs=[
                    mk_run(50, "completed", "success", 60),
                    mk_run(51, "action_required", None, 5),
                ]
            ),
            repository=REPOSITORY,
            binding=binding(),
            now=now,
        )
        self.assertEqual(st_rerun_unknown.status, "unknown")
        self.assertFalse(st_rerun_unknown.is_succeeded)
        self.assertEqual(st_rerun_unknown.run_id, 51)

    def test_incompatible_legacy_branch_ci_422_vs_retryable_errors(self) -> None:
        import io
        from unittest import mock

        incompatible_errors = [
            (
                "unexpected_inputs",
                'gh: Unexpected inputs provided: ["pr_number", "base_ref"] (HTTP 422)',
            ),
            (
                "required_legacy_promote_pr_number",
                "gh: Required input 'promote_pr_number' not provided (HTTP 422)",
            ),
            (
                "missing_workflow_dispatch_trigger",
                "gh: Workflow does not have 'workflow_dispatch' trigger (HTTP 422)",
            ),
        ]
        for label, err_msg in incompatible_errors:
            with self.subTest(incompatible=label):
                self.assertTrue(bridge._is_incompatible_branch_ci_dispatch_error(err_msg))
                runner = self._FullCiFakeRunner(branch_ci_dispatch_error=err_msg)
                outcome = bridge.dispatch_branch_ci_if_needed(
                    runner, repository=REPOSITORY, binding=binding()
                )
                self.assertEqual(outcome.status, bridge.FULL_CI_OUTCOME_INCOMPATIBLE_HEAD)
                self.assertFalse(outcome.dispatched)
                self.assertIn("refresh", outcome.detail.lower())
                self.assertIn("re-handoff", outcome.detail.lower())
                self.assertIn("HTTP 422", outcome.detail)

                with self.assertRaises(bridge.IncompatibleBranchCiWorkflowError):
                    bridge._dispatch_branch_ci_workflow(
                        runner, repository=REPOSITORY, binding=binding(), required=True
                    )
                self.assertFalse(
                    bridge._dispatch_branch_ci_workflow(
                        runner, repository=REPOSITORY, binding=binding(), required=False
                    )
                )

                # bridge_review_decision and bridge_operator_acceptance keep recording proof
                # while surfacing full_ci_dispatched=False and the deterministic error.
                rev_runner = self._FullCiFakeRunner(branch_ci_dispatch_error=err_msg)
                rev_result = bridge.bridge_review_decision(
                    repository=REPOSITORY,
                    task_id="AUDIT-001",
                    actor="Codex2",
                    decision="approve",
                    message="Approved fast checks.",
                    binding=binding(),
                    runner=rev_runner,
                )
                self.assertFalse(rev_result.full_ci_dispatched)
                self.assertIn("incompatible legacy", rev_result.full_ci_dispatch_error)

                op_runner = self._FullCiFakeRunner(branch_ci_dispatch_error=err_msg)
                op_result = bridge.bridge_operator_acceptance(
                    repository=REPOSITORY,
                    task_id="AUDIT-001",
                    actor="Human/Ops",
                    message="Accepted exact head.",
                    binding=binding(),
                    runner=op_runner,
                )
                self.assertFalse(op_result["full_ci_dispatched"])
                self.assertIn("incompatible legacy", op_result["full_ci_dispatch_error"])

                # CLI dispatch-full-ci exits 1 and prints ::error:: for incompatible_head.
                cli_runner = self._FullCiFakeRunner(branch_ci_dispatch_error=err_msg)
                stdout_buf = io.StringIO()
                stderr_buf = io.StringIO()
                with (
                    mock.patch.object(bridge, "GhJsonRunner", return_value=cli_runner),
                    mock.patch.object(sys, "stdout", stdout_buf),
                    mock.patch.object(sys, "stderr", stderr_buf),
                ):
                    rc = bridge.main(
                        [
                            "dispatch-full-ci",
                            "--repository",
                            REPOSITORY,
                            "--pr",
                            "4269",
                            "--head-sha",
                            HEAD,
                            "--head-branch",
                            "task/AUDIT-001",
                            "--base",
                            "dev",
                        ]
                    )
                self.assertEqual(rc, 1)
                self.assertEqual(
                    json.loads(stdout_buf.getvalue())["status"],
                    bridge.FULL_CI_OUTCOME_INCOMPATIBLE_HEAD,
                )
                self.assertIn("::error::", stderr_buf.getvalue())

        retryable_errors = [
            ("http_503", "HTTP 503 Service Unavailable"),
            ("http_502", "HTTP 502 Bad Gateway"),
            ("http_429", "HTTP 429 API rate limit exceeded"),
            ("timeout", "GitHub review bridge timed out after 15s"),
            ("no_ref_422", "gh: No ref found for: task/AUDIT-001 (HTTP 422)"),
            ("disabled_422", "gh: Workflow is disabled (HTTP 422)"),
            ("bare_422", "gh: Unprocessable Entity (HTTP 422)"),
            ("http_500_with_text", "Unexpected inputs provided (HTTP 500)"),
        ]
        for label, err_msg in retryable_errors:
            with self.subTest(retryable=label):
                self.assertFalse(bridge._is_incompatible_branch_ci_dispatch_error(err_msg))
                runner = self._FullCiFakeRunner(branch_ci_dispatch_error=err_msg)
                outcome = bridge.dispatch_branch_ci_if_needed(
                    runner, repository=REPOSITORY, binding=binding()
                )
                self.assertEqual(outcome.status, "dispatch_failed")
                self.assertFalse(outcome.dispatched)
                with self.assertRaises(bridge.GitHubReviewBridgeError) as ctx:
                    bridge._dispatch_branch_ci_workflow(
                        runner, repository=REPOSITORY, binding=binding(), required=True
                    )
                self.assertNotIsInstance(ctx.exception, bridge.IncompatibleBranchCiWorkflowError)

    def test_branch_ci_runs_pagination_and_early_truncation_fail_closed(self) -> None:
        from datetime import datetime, timedelta, timezone

        now = 1_800_000_000.0

        def ts(age_minutes: int) -> str:
            return (
                datetime.fromtimestamp(now, tz=timezone.utc)
                - timedelta(minutes=age_minutes)
            ).isoformat().replace("+00:00", "Z")

        def mk_run(run_id: int, status: str, conclusion: str | None, age_m: int) -> dict[str, Any]:
            return {
                "id": run_id,
                "event": "workflow_dispatch",
                "head_sha": HEAD,
                "head_branch": "task/AUDIT-001",
                "display_title": f"Branch CI Gate PR#4269 {HEAD}",
                "status": status,
                "conclusion": conclusion,
                "created_at": ts(age_m + 5),
                "updated_at": ts(age_m),
            }

        class _PaginatedRunner(self._FullCiFakeRunner):
            def __init__(
                self,
                *,
                pages: Mapping[int, Any],
                total_count: int | None = None,
                ignore_page: bool = False,
                page_errors: Mapping[int, str] | None = None,
            ) -> None:
                super().__init__()
                self.pages = dict(pages)
                self.total_count = total_count
                self.ignore_page = ignore_page
                self.page_errors = dict(page_errors or {})
                self.requested_endpoints: list[str] = []

            def run_json(self, args: Sequence[str], *, payload: Mapping[str, Any] | None = None) -> Any:
                joined = " ".join(str(arg) for arg in args)
                if f"repos/{REPOSITORY}/actions/workflows/{self.branch_ci_workflow_id}/runs" in joined:
                    endpoint = str(args[-1])
                    self.requested_endpoints.append(endpoint)
                    if self.ignore_page:
                        page = 1
                    else:
                        match = re.search(r"[?&]page=(\d+)", endpoint)
                        page = int(match.group(1)) if match else 1
                    if page in self.page_errors:
                        raise bridge.GitHubReviewBridgeError(self.page_errors[page])
                    body: dict[str, Any] = {"workflow_runs": list(self.pages.get(page, []))}
                    if self.total_count is not None:
                        body["total_count"] = self.total_count
                    return body
                return super().run_json(args, payload=payload)

        hundred_successes = [mk_run(i, "completed", "success", 200 - i) for i in range(1, 101)]
        newer_failure = mk_run(101, "completed", "failure", 1)

        # Case 1: total_count=101, page 1 = 100 successes, page 2 = newer failure -> fetches page 2, detects failure.
        paged_runner = _PaginatedRunner(
            pages={1: hundred_successes, 2: [newer_failure]},
            total_count=101,
        )
        state = bridge.inspect_branch_ci_dispatch_state(
            paged_runner, repository=REPOSITORY, binding=binding(), now=now
        )
        self.assertEqual(len(paged_runner.requested_endpoints), 2)
        self.assertIn("&page=2", paged_runner.requested_endpoints[1])
        self.assertEqual(state.run_id, 101)
        self.assertEqual(state.run_conclusion, "failure")
        self.assertFalse(state.is_succeeded)

        # Case 2: page-unaware mock returns same 100 successes on every page -> stops cleanly, fails closed unknown.
        unaware_runner = _PaginatedRunner(
            pages={1: hundred_successes},
            total_count=101,
            ignore_page=True,
        )
        unaware_state = bridge.inspect_branch_ci_dispatch_state(
            unaware_runner, repository=REPOSITORY, binding=binding(), now=now
        )
        self.assertEqual(unaware_state.status, "unknown")
        self.assertFalse(unaware_state.is_succeeded)
        self.assertEqual(len(unaware_runner.requested_endpoints), 2)
        self.assertEqual(
            bridge.dispatch_branch_ci_if_needed(
                unaware_runner, repository=REPOSITORY, binding=binding(), now=now
            ).status,
            "unknown",
        )
        self.assertEqual(unaware_runner.branch_ci_dispatches, [])

        # Case 3: truncation wins BEFORE active_matches and success (page 2 HTTP 502 or empty).
        active_page1 = hundred_successes[:99] + [mk_run(100, "in_progress", None, 2)]
        for label, pages, page_errors in (
            ("page2_502", {1: active_page1}, {2: "HTTP 502 Bad Gateway"}),
            ("page2_empty", {1: active_page1, 2: []}, {}),
        ):
            with self.subTest(truncated=label):
                trunc_runner = _PaginatedRunner(
                    pages=pages,
                    total_count=101,
                    page_errors=page_errors,
                )
                trunc_state = bridge.inspect_branch_ci_dispatch_state(
                    trunc_runner, repository=REPOSITORY, binding=binding(), now=now
                )
                self.assertEqual(trunc_state.status, "unknown")
                self.assertFalse(trunc_state.is_succeeded)
                self.assertEqual(
                    bridge.dispatch_branch_ci_if_needed(
                        trunc_runner, repository=REPOSITORY, binding=binding(), now=now
                    ).status,
                    "unknown",
                )
                self.assertEqual(trunc_runner.branch_ci_dispatches, [])

        # Case 4: hitting FULL_CI_RUNS_MAX_PAGES cap with total_count=1001 fails closed as unknown.
        many_pages = {
            p: [
                mk_run((p - 1) * 100 + i, "completed", "success", 2000 - ((p - 1) * 100 + i))
                for i in range(1, 101)
            ]
            for p in range(1, bridge.FULL_CI_RUNS_MAX_PAGES + 1)
        }
        cap_runner = _PaginatedRunner(pages=many_pages, total_count=1001)
        cap_state = bridge.inspect_branch_ci_dispatch_state(
            cap_runner, repository=REPOSITORY, binding=binding(), now=now
        )
        self.assertEqual(cap_state.status, "unknown")
        self.assertFalse(cap_state.is_succeeded)
        self.assertEqual(len(cap_runner.requested_endpoints), bridge.FULL_CI_RUNS_MAX_PAGES)
        self.assertIn("1001", cap_state.detail)
        self.assertEqual(cap_runner.branch_ci_dispatches, [])

    def test_inspect_branch_ci_dispatch_state_exposes_fetched_runs_only_when_complete(
        self,
    ) -> None:
        from datetime import datetime, timedelta, timezone

        now = 1_800_000_000.0

        def ts(age_minutes: int) -> str:
            return (
                datetime.fromtimestamp(now, tz=timezone.utc)
                - timedelta(minutes=age_minutes)
            ).isoformat().replace("+00:00", "Z")

        def mk_run(run_id: int, status: str, conclusion: str | None, age_m: int) -> dict[str, Any]:
            return {
                "id": run_id,
                "event": "workflow_dispatch",
                "head_sha": HEAD,
                "head_branch": "task/AUDIT-001",
                "display_title": f"Branch CI Gate PR#4269 {HEAD}",
                "status": status,
                "conclusion": conclusion,
                "created_at": ts(age_m + 5),
                "updated_at": ts(age_m),
            }

        class _SnapRunner(self._FullCiFakeRunner):
            def __init__(
                self,
                *,
                pages: Mapping[int, Any],
                total_count: int | None = None,
                error: str = "",
            ) -> None:
                super().__init__()
                self.pages = dict(pages)
                self.total_count = total_count
                self.error = error

            def run_json(self, args: Sequence[str], *, payload: Mapping[str, Any] | None = None) -> Any:
                joined = " ".join(str(arg) for arg in args)
                if f"repos/{REPOSITORY}/actions/workflows/{self.branch_ci_workflow_id}/runs" in joined:
                    if self.error:
                        raise bridge.GitHubReviewBridgeError(self.error)
                    match = re.search(r"[?&]page=(\d+)", str(args[-1]))
                    page = int(match.group(1)) if match else 1
                    body = self.pages.get(page, {"workflow_runs": []})
                    if isinstance(body, dict) and "workflow_runs" not in body:
                        return body
                    result: dict[str, Any] = {"workflow_runs": list(body)}
                    if self.total_count is not None:
                        result["total_count"] = self.total_count
                    return result
                return super().run_json(args, payload=payload)

        hundred = [mk_run(i, "completed", "success", 200 - i) for i in range(1, 101)]
        latest = mk_run(101, "completed", "failure", 1)

        complete = bridge.inspect_branch_ci_dispatch_state(
            _SnapRunner(pages={1: hundred, 2: [latest]}, total_count=101),
            repository=REPOSITORY,
            binding=binding(),
            now=now,
        )
        self.assertIsNotNone(complete.fetched_runs)
        assert complete.fetched_runs is not None
        self.assertEqual(len(complete.fetched_runs), 101)
        self.assertEqual(complete.fetched_runs[-1]["id"], 101)

        errored = bridge.inspect_branch_ci_dispatch_state(
            _SnapRunner(pages={}, error="HTTP 502 Bad Gateway"),
            repository=REPOSITORY,
            binding=binding(),
            now=now,
        )
        self.assertEqual(errored.status, "unknown")
        self.assertIsNone(errored.fetched_runs)

        malformed = bridge.inspect_branch_ci_dispatch_state(
            _SnapRunner(pages={1: {"total_count": 1}}),
            repository=REPOSITORY,
            binding=binding(),
            now=now,
        )
        self.assertEqual(malformed.status, "unknown")
        self.assertIsNone(malformed.fetched_runs)

        truncated = bridge.inspect_branch_ci_dispatch_state(
            _SnapRunner(pages={1: hundred, 2: []}, total_count=101),
            repository=REPOSITORY,
            binding=binding(),
            now=now,
        )
        self.assertEqual(truncated.status, "unknown")
        self.assertIsNone(truncated.fetched_runs)


class PreDispatchConfirmationTests(unittest.TestCase):
    """A POST needs the repository runs view to agree there is nothing to reuse.

    Run ids, heads and branches are the historical #9497 / #9505 duplicates of
    2026-12-29. The omitted or untitled first answers are offline
    reproductions: what GitHub returned at the second dispatch was not kept.
    """

    WORKFLOW_ID = 278205246
    SAMPLES = (
        (
            9497,
            "d1751e2c0a7972204c9a3737a410a383937b9d13",
            "task/FIX-PERSONA-TOOL-MCP-READBACK-HOSTED-REGRESSION-20261228-DEV-5",
            52571193334,
            "in_progress",
        ),
        (
            9505,
            "acd401edfe1f7a377b02edfce47d690cde0bb1c6",
            "task/TEMPLATE-SEARCH-RUN-BUDGET-20261224-DEV-1",
            52576555760,
            "queued",
        ),
    )

    def _run(self, sample=None, **overrides: Any) -> dict[str, Any]:
        pr, head, branch, run_id, status = sample or self.SAMPLES[0]
        return {
            "id": run_id,
            "workflow_id": self.WORKFLOW_ID,
            "run_attempt": 1,
            "event": "workflow_dispatch",
            "head_sha": head,
            "head_branch": branch,
            "display_title": f"Branch CI Gate PR#{pr} {head}",
            "status": status,
            "conclusion": None,
            "created_at": "2026-12-29T17:07:49Z",
            "updated_at": "2026-12-29T17:20:00Z",
            **overrides,
        }

    def _dispatch(
        self,
        *,
        workflow_view: list[dict[str, Any]],
        repository_view: Any,
        sample=None,
        recover: bool = True,
        now: float | None = None,
    ) -> tuple[Any, int]:
        pr, head, branch, _, _ = sample or self.SAMPLES[0]
        workflow_id = self.WORKFLOW_ID
        posts: list[Any] = []

        class Runner:
            def run_json(self, args, *, payload=None):
                endpoint = " ".join(args)
                if endpoint.endswith("/actions/workflows?per_page=100"):
                    return {
                        "workflows": [
                            {"id": workflow_id, "name": "Branch CI Gate", "state": "active"}
                        ]
                    }
                if endpoint.endswith("/dispatches --input -"):
                    posts.append(payload)
                    return None
                if f"/actions/workflows/{workflow_id}/runs?" in endpoint:
                    return {"workflow_runs": workflow_view}
                assert f"/actions/runs?event=workflow_dispatch&head_sha={head}" in endpoint
                if isinstance(repository_view, Exception):
                    raise repository_view
                if isinstance(repository_view, list):
                    return {"workflow_runs": repository_view}
                return repository_view

        outcome = bridge.dispatch_branch_ci_if_needed(
            Runner(),
            repository=REPOSITORY,
            binding={"pr": pr, "head_sha": head, "head_branch": branch, "base": "dev"},
            recover=recover,
            now=now,
        )
        return outcome, len(posts)

    def test_historical_duplicates_are_not_redispatched(self) -> None:
        for sample in self.SAMPLES:
            for state in ({}, {"status": "completed", "conclusion": "success"}):
                live = self._run(sample, **state)
                untitled = {**live, "display_title": "Branch CI Gate"}
                for label, first in (("omitted", []), ("untitled", [untitled])):
                    with self.subTest(pr=sample[0], first=label, state=state):
                        outcome, posts = self._dispatch(
                            sample=sample, workflow_view=first, repository_view=[live]
                        )
                        self.assertEqual(posts, 0)
                        self.assertEqual(outcome.status, "dispatched")
                        self.assertEqual(outcome.run_id, sample[3])

    def test_untitled_first_answer_not_resolved_by_id_never_dispatches(self) -> None:
        for sample in self.SAMPLES:
            manual = self._run(sample, id=1, display_title=f"Branch CI Gate {sample[1]}")
            for state in ({}, {"status": "completed", "conclusion": "success"}):
                untitled = self._run(sample, display_title="Branch CI Gate", **state)
                ended = {**untitled, "status": "completed", "conclusion": "failure"}
                for label, second in (("omitted", []), ("manual_only", [manual]), ("ended", [ended])):
                    with self.subTest(pr=sample[0], second=label, state=state):
                        outcome, posts = self._dispatch(
                            sample=sample, workflow_view=[untitled], repository_view=second
                        )
                        self.assertEqual((outcome.status, posts), ("unknown", 0), outcome.detail)

    def test_untitled_run_later_titled_as_someone_else_still_dispatches(self) -> None:
        head = self.SAMPLES[0][1]
        untitled = self._run(display_title="Branch CI Gate")
        for label, title in (("other_pr", f"Branch CI Gate PR#1 {head}"), ("manual", f"Branch CI Gate {head}")):
            with self.subTest(label):
                outcome, posts = self._dispatch(
                    workflow_view=[untitled],
                    repository_view=[{**untitled, "display_title": title}],
                )
                self.assertEqual((outcome.status, posts), ("dispatched_now", 1), outcome.detail)

    def test_unconfirmable_second_view_never_dispatches(self) -> None:
        failed = self._run(status="completed", conclusion="failure")
        rerun = {**failed, "run_attempt": 2, "status": "waiting_for_something_new"}
        untitled = self._run(display_title="Branch CI Gate")
        unnamed = {**untitled, "status": "completed", "conclusion": "failure"}
        bare = {**failed, "display_title": "Branch CI Gate"}
        cases = {
            "known_id_untitled_same_attempt": ([failed], [bare]),
            "known_id_untitled_attempt_1_to_2": ([failed], [{**bare, "run_attempt": 2}]),
            "known_id_untitled_attempt_2_to_3": (
                [{**failed, "run_attempt": 2}],
                [{**bare, "run_attempt": 3}],
            ),
            "untitled_failure_only_in_first_view": ([unnamed], []),
            "untitled_failure_only_in_second_view": ([], [unnamed]),
            "untitled_failure_in_both": ([unnamed], [unnamed]),
            "query_failed": ([], bridge.GitHubReviewBridgeError("HTTP 503")),
            "malformed": ([], {}),
            "truncated": ([], {"total_count": 2, "workflow_runs": [failed]}),
            "untitled_in_both": ([untitled], [untitled]),
            "failure_only_in_second_view": ([], [failed]),
            "failure_missing_from_second_view": ([failed], []),
            "newer_attempt_in_second_view": ([failed], [rerun]),
        }
        for label, (first, second) in cases.items():
            with self.subTest(label):
                outcome, posts = self._dispatch(workflow_view=first, repository_view=second)
                self.assertEqual(posts, 0)
                self.assertEqual(outcome.status, "unknown", outcome.detail)

    def test_views_must_agree_on_the_time_that_starts_the_cooldown(self) -> None:
        now = bridge._parse_iso_timestamp("2026-12-29T17:50:00Z")
        failed = self._run(
            status="completed", conclusion="failure", created_at="2026-12-29T17:00:00Z"
        )
        old, recent = "2026-12-29T17:10:00Z", "2026-12-29T17:49:00Z"
        cases = {
            "old_then_recent": (old, recent, "unknown", 0),
            "missing_then_recent": (None, recent, "unknown", 0),
            "recent_then_old": (recent, old, "dispatched", 0),
            "old_then_missing": (old, None, "unknown", 0),
            "both_recent": (recent, recent, "dispatched", 0),
            "both_old": (old, old, "dispatched_now", 1),
            "same_instant_other_format": (old, "2026-12-29T17:10:00+00:00", "dispatched_now", 1),
            "both_fall_back_to_created": (None, None, "dispatched_now", 1),
        }
        for label, (first, second, status, expected_posts) in cases.items():
            with self.subTest(label):
                outcome, posts = self._dispatch(
                    workflow_view=[{**failed, "updated_at": first}],
                    repository_view=[{**failed, "updated_at": second}],
                    now=now,
                )
                self.assertEqual((outcome.status, posts), (status, expected_posts), outcome.detail)
        with self.subTest("no_usable_time_in_second_view"):
            outcome, posts = self._dispatch(
                workflow_view=[failed],
                repository_view=[{**failed, "created_at": None, "updated_at": None}],
                now=now,
            )
            self.assertEqual((outcome.status, posts), ("unknown", 0), outcome.detail)

    def test_rerun_in_progress_in_second_view_is_not_redispatched(self) -> None:
        failed = self._run(status="completed", conclusion="failure")
        outcome, posts = self._dispatch(
            workflow_view=[failed],
            repository_view=[{**failed, "run_attempt": 2, "status": "in_progress", "conclusion": None}],
        )
        self.assertEqual((outcome.status, posts), ("dispatched", 0))

    def test_first_dispatch_and_bounded_recovery_still_post_exactly_once(self) -> None:
        pr, head, _, _, _ = self.SAMPLES[0]
        failed = self._run(status="completed", conclusion="failure")
        older_green = self._run(
            id=1, status="completed", conclusion="success", updated_at="2026-12-29T17:10:00Z"
        )
        cases = {
            "no_run": ([], []),
            "other_pr": ([], [self._run(display_title=f"Branch CI Gate PR#1 {head}")]),
            "other_head": ([], [self._run(head_sha="f" * 40, display_title=f"Branch CI Gate PR#{pr} {'f' * 40}")]),
            "other_branch": ([], [self._run(head_branch="task/OTHER")]),
            "other_workflow": ([], [self._run(workflow_id=1)]),
            "manual_without_pr_number": ([], [self._run(display_title=f"Branch CI Gate {head}")]),
            "known_failure": ([failed], [failed]),
            "known_older_green_and_newer_failure": ([older_green, failed], [older_green, failed]),
        }
        for label, (first, second) in cases.items():
            with self.subTest(label):
                outcome, posts = self._dispatch(workflow_view=first, repository_view=second)
                self.assertEqual((outcome.status, posts), ("dispatched_now", 1), outcome.detail)


if __name__ == "__main__":
    unittest.main()
