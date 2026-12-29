#!/usr/bin/env python3
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import canonical_review_gate_ci as gate_ci
import github_review_bridge as bridge
import test_github_review_bridge as bridge_tests

HEAD = "b" * 40
REPOSITORY = "ajoe734/pantheon"


def _lookup(found_refs: dict) -> gate_ci.TagLookup:
    def lookup(repository: str, ref: str):
        return found_refs.get((repository, ref))

    return lookup


class ResolveTaskIdTests(unittest.TestCase):
    def test_matches_task_branch_prefix(self) -> None:
        self.assertEqual(
            gate_ci.resolve_task_id("task/SUP-DISPATCH-EXPLAIN-TOOL-20260804"),
            "SUP-DISPATCH-EXPLAIN-TOOL-20260804",
        )

    def test_rejects_non_task_branch(self) -> None:
        self.assertIsNone(gate_ci.resolve_task_id("feature/some-branch"))
        self.assertIsNone(gate_ci.resolve_task_id("dev"))
        self.assertIsNone(gate_ci.resolve_task_id(""))

    def test_rejects_prefix_with_no_id(self) -> None:
        self.assertIsNone(gate_ci.resolve_task_id("task/"))

    def test_honors_custom_prefix(self) -> None:
        self.assertEqual(gate_ci.resolve_task_id("wk/FOO-1", prefix="wk/"), "FOO-1")


class ReviewProofTagExistsTests(unittest.TestCase):
    """Pure logic, no live `gh` calls -- the lookup is injected."""

    def test_true_when_the_exact_ref_is_returned(self) -> None:
        ref = f"refs/tags/pantheon-review/approve/{HEAD}"
        lookup = _lookup({(REPOSITORY, ref): {"ref": ref, "object": {"sha": HEAD, "type": "commit"}}})
        self.assertTrue(
            gate_ci.review_proof_tag_exists(repository=REPOSITORY, head_sha=HEAD, lookup=lookup)
        )

    def test_peeled_annotated_tag_succeeds(self) -> None:
        ref = f"refs/tags/pantheon-review/approve/{HEAD}"
        tag_sha = "1" * 40
        lookup = _lookup(
            {
                (REPOSITORY, ref): {"ref": ref, "object": {"sha": tag_sha, "type": "tag"}},
                (REPOSITORY, tag_sha): {"sha": tag_sha, "object": {"sha": HEAD, "type": "commit"}},
            }
        )
        self.assertTrue(
            gate_ci.review_proof_tag_exists(repository=REPOSITORY, head_sha=HEAD, lookup=lookup)
        )

    def test_tag_pointing_to_different_commit_fails(self) -> None:
        ref = f"refs/tags/pantheon-review/approve/{HEAD}"
        other_sha = "c" * 40
        lookup = _lookup({(REPOSITORY, ref): {"ref": ref, "object": {"sha": other_sha, "type": "commit"}}})
        self.assertFalse(
            gate_ci.review_proof_tag_exists(repository=REPOSITORY, head_sha=HEAD, lookup=lookup)
        )

    def test_peeling_depth_exceeded_fails(self) -> None:
        ref = f"refs/tags/pantheon-review/approve/{HEAD}"
        chain = {}
        prev = ref
        for i in range(1, 8):
            sha = f"{i:040x}"
            next_sha = f"{i+1:040x}"
            if prev == ref:
                chain[(REPOSITORY, ref)] = {"ref": ref, "object": {"sha": sha, "type": "tag"}}
            chain[(REPOSITORY, sha)] = {"sha": sha, "object": {"sha": next_sha, "type": "tag"}}
            prev = sha
        lookup = _lookup(chain)
        self.assertFalse(
            gate_ci.review_proof_tag_exists(repository=REPOSITORY, head_sha=HEAD, lookup=lookup)
        )

    def test_malformed_object_payload_fails(self) -> None:
        ref = f"refs/tags/pantheon-review/approve/{HEAD}"
        lookup = _lookup({(REPOSITORY, ref): {"ref": ref, "object": "not-a-dict"}})
        self.assertFalse(
            gate_ci.review_proof_tag_exists(repository=REPOSITORY, head_sha=HEAD, lookup=lookup)
        )

    def test_false_when_lookup_returns_nothing(self) -> None:
        lookup = _lookup({})
        self.assertFalse(
            gate_ci.review_proof_tag_exists(repository=REPOSITORY, head_sha=HEAD, lookup=lookup)
        )

    def test_false_when_lookup_returns_a_mismatched_ref(self) -> None:
        # Defends against a hypothetically sloppy lookup implementation
        # returning some other ref's payload.
        ref = f"refs/tags/pantheon-review/approve/{HEAD}"
        other_ref = f"refs/tags/pantheon-review/approve/{'c' * 40}"
        lookup = _lookup({(REPOSITORY, ref): {"ref": other_ref, "object": {"sha": HEAD, "type": "commit"}}})
        self.assertFalse(
            gate_ci.review_proof_tag_exists(repository=REPOSITORY, head_sha=HEAD, lookup=lookup)
        )


class BuildStatusPayloadTests(unittest.TestCase):
    """SUP-REVIEW-GATE-GIT-NATIVE-PROOF-20260804: every case here must yield
    an explicit posted status, success or failure, never silence -- and none
    of these cases touch the network beyond the single injected lookup."""

    def test_non_task_branch_fails_closed_with_explicit_reason(self) -> None:
        payload = gate_ci.build_status_payload(
            head_ref="feature/x", repository=REPOSITORY, head_sha=HEAD, lookup=_lookup({})
        )
        self.assertEqual(payload["state"], "failure")
        self.assertEqual(payload["context"], "Pantheon canonical review gate")
        self.assertIn("does not match", payload["description"])

    def test_tooling_delivery_succeeds_without_a_product_review_proof(self) -> None:
        payload = gate_ci.build_status_payload(
            head_ref="agent/tooling-repair",
            repository=REPOSITORY,
            head_sha=HEAD,
            delivery_class="tooling",
            lookup=mock.Mock(),
        )
        self.assertEqual(payload["state"], "success")
        self.assertIn("development tooling", payload["description"])

    def test_unknown_delivery_class_fails_closed(self) -> None:
        payload = gate_ci.build_status_payload(
            head_ref="task/SUP-X",
            repository=REPOSITORY,
            head_sha=HEAD,
            delivery_class="anything-goes",
            lookup=_lookup({}),
        )
        self.assertEqual(payload["state"], "failure")
        self.assertIn("unknown delivery class", payload["description"])

    def test_task_branch_without_proof_tag_fails_closed(self) -> None:
        payload = gate_ci.build_status_payload(
            head_ref="task/SUP-X", repository=REPOSITORY, head_sha=HEAD, lookup=_lookup({})
        )
        self.assertEqual(payload["state"], "failure")
        self.assertIn("SUP-X", payload["description"])
        self.assertIn("no review-proof tag", payload["description"])

    def test_task_branch_with_proof_tag_at_this_head_succeeds(self) -> None:
        ref = f"refs/tags/pantheon-review/approve/{HEAD}"
        payload = gate_ci.build_status_payload(
            head_ref="task/SUP-X",
            repository=REPOSITORY,
            head_sha=HEAD,
            lookup=_lookup({(REPOSITORY, ref): {"ref": ref, "object": {"sha": HEAD, "type": "commit"}}}),
        )
        self.assertEqual(payload["state"], "success")
        self.assertIn("SUP-X", payload["description"])

    def test_task_branch_with_operator_acceptance_at_this_head_succeeds(self) -> None:
        ref = f"refs/tags/pantheon-review/operator-accept/{HEAD}"
        payload = gate_ci.build_status_payload(
            head_ref="task/SUP-X",
            repository=REPOSITORY,
            head_sha=HEAD,
            lookup=_lookup({(REPOSITORY, ref): {"ref": ref, "object": {"sha": HEAD, "type": "commit"}}}),
        )
        self.assertEqual(payload["state"], "success")
        self.assertIn("Human/Ops", payload["description"])

    def test_task_branch_with_reopen_tag_fails_closed(self) -> None:
        reopen_ref = f"refs/tags/pantheon-review/reopen/{HEAD}"
        payload = gate_ci.build_status_payload(
            head_ref="task/SUP-X",
            repository=REPOSITORY,
            head_sha=HEAD,
            lookup=_lookup({(REPOSITORY, reopen_ref): {"ref": reopen_ref, "object": {"sha": HEAD, "type": "commit"}}}),
        )
        self.assertEqual(payload["state"], "failure")
        self.assertIn("reopened for head", payload["description"])

    def test_conflicting_approve_and_reopen_tags_fails_closed(self) -> None:
        approve_ref = f"refs/tags/pantheon-review/approve/{HEAD}"
        reopen_ref = f"refs/tags/pantheon-review/reopen/{HEAD}"
        payload = gate_ci.build_status_payload(
            head_ref="task/SUP-X",
            repository=REPOSITORY,
            head_sha=HEAD,
            lookup=_lookup(
                {
                    (REPOSITORY, approve_ref): {"ref": approve_ref, "object": {"sha": HEAD, "type": "commit"}},
                    (REPOSITORY, reopen_ref): {"ref": reopen_ref, "object": {"sha": HEAD, "type": "commit"}},
                }
            ),
        )
        self.assertEqual(payload["state"], "failure")
        self.assertIn("conflicting review-proof tags", payload["description"])

    def test_reopen_tag_malformed_object_none_with_valid_approve_fails_closed(self) -> None:
        approve_ref = f"refs/tags/pantheon-review/approve/{HEAD}"
        reopen_ref = f"refs/tags/pantheon-review/reopen/{HEAD}"
        payload = gate_ci.build_status_payload(
            head_ref="task/SUP-X",
            repository=REPOSITORY,
            head_sha=HEAD,
            lookup=_lookup(
                {
                    (REPOSITORY, approve_ref): {"ref": approve_ref, "object": {"sha": HEAD, "type": "commit"}},
                    (REPOSITORY, reopen_ref): {"ref": reopen_ref, "object": None},
                }
            ),
        )
        self.assertEqual(payload["state"], "failure")
        self.assertIn("cannot verify absence of reopen tag", payload["description"])

    def test_reopen_tag_mismatched_target_with_valid_approve_fails_closed(self) -> None:
        approve_ref = f"refs/tags/pantheon-review/approve/{HEAD}"
        reopen_ref = f"refs/tags/pantheon-review/reopen/{HEAD}"
        mismatched_sha = "c" * 40
        payload = gate_ci.build_status_payload(
            head_ref="task/SUP-X",
            repository=REPOSITORY,
            head_sha=HEAD,
            lookup=_lookup(
                {
                    (REPOSITORY, approve_ref): {"ref": approve_ref, "object": {"sha": HEAD, "type": "commit"}},
                    (REPOSITORY, reopen_ref): {"ref": reopen_ref, "object": {"sha": mismatched_sha, "type": "commit"}},
                }
            ),
        )
        self.assertEqual(payload["state"], "failure")
        self.assertIn("cannot verify absence of reopen tag", payload["description"])

    def test_reopen_tag_api_error_with_valid_approve_fails_closed(self) -> None:
        approve_ref = f"refs/tags/pantheon-review/approve/{HEAD}"
        reopen_ref = f"refs/tags/pantheon-review/reopen/{HEAD}"
        def faulty_lookup(repo: str, target: str):
            if target == reopen_ref:
                raise gate_ci.GitHubReviewBridgeError("GitHub API 500 error")
            if target == approve_ref:
                return {"ref": approve_ref, "object": {"sha": HEAD, "type": "commit"}}
            return None
        payload = gate_ci.build_status_payload(
            head_ref="task/SUP-X",
            repository=REPOSITORY,
            head_sha=HEAD,
            lookup=faulty_lookup,
        )
        self.assertEqual(payload["state"], "failure")
        self.assertIn("cannot verify absence of reopen tag", payload["description"])

    def test_proof_tag_at_a_different_head_does_not_count(self) -> None:
        """This is the exact-head-binding property: a new commit after
        approval must not silently keep passing on the strength of an old
        head's tag."""

        old_head = "c" * 40
        ref = f"refs/tags/pantheon-review/approve/{old_head}"
        payload = gate_ci.build_status_payload(
            head_ref="task/SUP-X",
            repository=REPOSITORY,
            head_sha=HEAD,
            lookup=_lookup({(REPOSITORY, ref): {"ref": ref, "object": {"sha": old_head, "type": "commit"}}}),
        )
        self.assertEqual(payload["state"], "failure")

    def test_description_is_truncated_to_github_limit(self) -> None:
        payload = gate_ci.build_status_payload(
            head_ref="task/" + "X" * 300,
            repository=REPOSITORY,
            head_sha=HEAD,
            lookup=_lookup({}),
        )
        self.assertLessEqual(len(payload["description"]), 140)

    def test_gate_http_503_url_containing_404_must_fail_closed(self) -> None:
        from urllib.parse import unquote
        head = "404" + "a" * 37
        reopen_ref = f"refs/tags/{gate_ci.review_proof_tag_name(decision='reopen', head_sha=head)}"
        approve_ref = f"refs/tags/{gate_ci.review_proof_tag_name(decision='approve', head_sha=head)}"

        def api(args, **kwargs):
            endpoint = unquote(args[-1])
            if endpoint.endswith(approve_ref):
                return subprocess.CompletedProcess(
                    args=args,
                    returncode=0,
                    stdout=json.dumps({"ref": approve_ref, "object": {"type": "commit", "sha": head}}),
                    stderr="",
                )
            if endpoint.endswith(reopen_ref):
                return subprocess.CompletedProcess(
                    args=args,
                    returncode=1,
                    stdout="",
                    stderr=f"gh: Service Unavailable (HTTP 503) (https://api.github.com/{args[-1]})",
                )
            return subprocess.CompletedProcess(
                args=args,
                returncode=1,
                stdout="",
                stderr="gh: Not Found (HTTP 404)",
            )

        with mock.patch("subprocess.run", side_effect=api):
            result = gate_ci.build_status_payload(
                repository=REPOSITORY,
                head_ref="task/AUDIT-001",
                head_sha=head,
                target_url="https://example.invalid/offline",
            )
        self.assertEqual(result["state"], "failure")


class MainDryRunTests(unittest.TestCase):
    """`--dry-run` must never shell out to `gh`."""

    def test_dry_run_never_calls_gh_for_unregistered_branch(self) -> None:
        with (
            mock.patch.object(gate_ci, "default_tag_lookup") as lookup,
            mock.patch.object(gate_ci, "_post_status") as post_status,
        ):
            exit_code = gate_ci.main(
                [
                    "--repo",
                    REPOSITORY,
                    "--head-ref",
                    "feature/not-a-task",
                    "--head-sha",
                    HEAD,
                    "--dry-run",
                ]
            )
        lookup.assert_not_called()
        post_status.assert_not_called()
        self.assertEqual(exit_code, 1)

    def test_dry_run_checks_the_tag_but_never_posts(self) -> None:
        ref = f"refs/tags/pantheon-review/approve/{HEAD}"
        table = {(REPOSITORY, ref): {"ref": ref, "object": {"sha": HEAD, "type": "commit"}}}
        with (
            mock.patch.object(
                gate_ci, "default_tag_lookup", side_effect=lambda r, target: table.get((r, target))
            ) as lookup,
            mock.patch.object(gate_ci, "_post_status") as post_status,
        ):
            exit_code = gate_ci.main(
                ["--repo", REPOSITORY, "--head-ref", "task/SUP-X", "--head-sha", HEAD, "--dry-run"]
            )
        self.assertGreaterEqual(lookup.call_count, 1)
        post_status.assert_not_called()
        self.assertEqual(exit_code, 0)

    def test_non_dry_run_posts_the_computed_payload(self) -> None:
        with (
            mock.patch.object(gate_ci, "_github_review_bridge_required", return_value=True),
            mock.patch.object(gate_ci, "default_tag_lookup", return_value=None),
            mock.patch.object(gate_ci, "_post_status") as post_status,
        ):
            exit_code = gate_ci.main(
                ["--repo", REPOSITORY, "--head-ref", "task/SUP-X", "--head-sha", HEAD]
            )
        post_status.assert_called_once()
        self.assertEqual(post_status.call_args.kwargs["payload"]["state"], "failure")
        self.assertEqual(exit_code, 1)

    def test_post_status_failure_after_retries_exits_2_not_1(self) -> None:
        # A crash while posting (e.g. every retry hit a transient GitHub 5xx)
        # must be distinguishable from the designed "not yet approved, posted
        # a failing status" outcome, which also exits 1. Regression guard for
        # the bug where an uncaught exception here silently exited 1 too,
        # making the workflow's bash step treat "posted nothing at all" the
        # same as "correctly posted failure".
        with (
            mock.patch.object(gate_ci, "_github_review_bridge_required", return_value=True),
            mock.patch.object(gate_ci, "default_tag_lookup", return_value=None),
            mock.patch.object(
                gate_ci, "_post_status", side_effect=gate_ci.StatusPostError("boom")
            ) as post_status,
        ):
            exit_code = gate_ci.main(
                ["--repo", REPOSITORY, "--head-ref", "task/SUP-X", "--head-sha", HEAD]
            )
        post_status.assert_called_once()
        self.assertEqual(exit_code, gate_ci.EXIT_STATUS_POST_FAILED)
        self.assertNotEqual(exit_code, 1)

    def test_policy_false_non_dry_run_skips_gh_and_posts_no_status_for_both_delivery_classes(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "config.json"
            config_path.write_text(
                json.dumps(
                    {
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
                ),
                encoding="utf-8",
            )
            for delivery_class in ("product", "tooling"):
                with self.subTest(delivery_class=delivery_class):
                    stdout = io.StringIO()
                    with (
                        mock.patch.object(gate_ci, "CONFIG_PATH", config_path),
                        mock.patch.object(gate_ci, "default_tag_lookup") as lookup,
                        mock.patch.object(gate_ci, "_post_status") as post_status,
                        mock.patch.object(gate_ci.subprocess, "run") as run_proc,
                        contextlib.redirect_stdout(stdout),
                    ):
                        exit_code = gate_ci.main(
                            [
                                "--repo",
                                REPOSITORY,
                                "--head-ref",
                                "task/SUP-X",
                                "--head-sha",
                                HEAD,
                                "--delivery-class",
                                delivery_class,
                            ]
                        )
                    self.assertEqual(exit_code, 0)
                    lookup.assert_not_called()
                    post_status.assert_not_called()
                    run_proc.assert_not_called()
                    output = stdout.getvalue()
                    self.assertIn("::notice::", output)
                    self.assertIn("review_gate.github_review_bridge_required", output)

    def test_policy_true_config_keeps_publishing_behaviour(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "config.json"
            config_path.write_text(
                json.dumps(
                    {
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
                ),
                encoding="utf-8",
            )
            stdout = io.StringIO()
            with (
                mock.patch.object(gate_ci, "CONFIG_PATH", config_path),
                mock.patch.object(gate_ci, "default_tag_lookup", return_value=None) as lookup,
                mock.patch.object(gate_ci, "_post_status") as post_status,
                contextlib.redirect_stdout(stdout),
            ):
                exit_code = gate_ci.main(
                    ["--repo", REPOSITORY, "--head-ref", "task/SUP-X", "--head-sha", HEAD]
                )
            self.assertEqual(exit_code, 1)
            self.assertGreaterEqual(lookup.call_count, 1)
            post_status.assert_called_once()
            self.assertEqual(post_status.call_args.kwargs["payload"]["state"], "failure")
            self.assertNotIn("::notice::", stdout.getvalue())

    def test_missing_unreadable_or_contradictory_config_warns_and_keeps_publishing(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            missing_path = Path(tmpdir) / "missing-config.json"
            unreadable_path = Path(tmpdir) / "unreadable-config.json"
            unreadable_path.write_text("{not valid json", encoding="utf-8")
            contradictory_path = Path(tmpdir) / "contradictory-config.json"
            contradictory_path.write_text(
                json.dumps(
                    {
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
                ),
                encoding="utf-8",
            )
            cases = {
                "missing": missing_path,
                "unreadable": unreadable_path,
                "contradictory": contradictory_path,
            }
            for label, path in cases.items():
                with self.subTest(case=label):
                    stdout = io.StringIO()
                    with (
                        mock.patch.object(gate_ci, "CONFIG_PATH", path),
                        mock.patch.object(gate_ci, "default_tag_lookup", return_value=None),
                        mock.patch.object(gate_ci, "_post_status") as post_status,
                        contextlib.redirect_stdout(stdout),
                    ):
                        exit_code = gate_ci.main(
                            [
                                "--repo",
                                REPOSITORY,
                                "--head-ref",
                                "task/SUP-X",
                                "--head-sha",
                                HEAD,
                            ]
                        )
                    self.assertEqual(exit_code, 1)
                    post_status.assert_called_once()
                    self.assertEqual(
                        post_status.call_args.kwargs["payload"]["state"], "failure"
                    )
                    self.assertIn("::warning::", stdout.getvalue())

    def test_dry_run_output_and_exit_code_stay_unchanged_under_both_policy_values(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            false_config = Path(tmpdir) / "false-config.json"
            false_config.write_text(
                json.dumps(
                    {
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
                ),
                encoding="utf-8",
            )
            true_config = Path(tmpdir) / "true-config.json"
            true_config.write_text(
                json.dumps(
                    {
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
                ),
                encoding="utf-8",
            )
            ref = f"refs/tags/pantheon-review/approve/{HEAD}"
            approved_table = {
                (REPOSITORY, ref): {"ref": ref, "object": {"sha": HEAD, "type": "commit"}}
            }
            scenarios = [
                ("unapproved_product", {}, "task/SUP-X", "product", 1),
                ("approved_product", approved_table, "task/SUP-X", "product", 0),
                ("tooling", {}, "task/SUP-X", "tooling", 0),
            ]
            for name, table, head_ref, delivery_class, expected_rc in scenarios:
                with self.subTest(scenario=name):
                    outputs: list[str] = []
                    exit_codes: list[int] = []
                    for cfg in (false_config, true_config):
                        buf = io.StringIO()
                        with (
                            mock.patch.object(gate_ci, "CONFIG_PATH", cfg),
                            mock.patch.object(
                                gate_ci,
                                "default_tag_lookup",
                                side_effect=lambda r, target, t=table: t.get((r, target)),
                            ),
                            mock.patch.object(gate_ci, "_post_status") as post_status,
                            contextlib.redirect_stdout(buf),
                        ):
                            rc = gate_ci.main(
                                [
                                    "--repo",
                                    REPOSITORY,
                                    "--head-ref",
                                    head_ref,
                                    "--head-sha",
                                    HEAD,
                                    "--delivery-class",
                                    delivery_class,
                                    "--dry-run",
                                ]
                            )
                        post_status.assert_not_called()
                        outputs.append(buf.getvalue())
                        exit_codes.append(rc)
                    self.assertEqual(exit_codes, [expected_rc, expected_rc])
                    self.assertEqual(outputs[0], outputs[1])
                    parsed_payload = json.loads(outputs[0])
                    self.assertEqual(
                        parsed_payload["state"],
                        "success" if expected_rc == 0 else "failure",
                    )


class PostStatusRetryTests(unittest.TestCase):
    """`_post_status` itself: retry-with-backoff around the `gh api` POST."""

    def _run(self, side_effect) -> None:
        with (
            mock.patch.object(gate_ci.subprocess, "run", side_effect=side_effect) as run,
            mock.patch.object(gate_ci.time, "sleep") as sleep,
        ):
            gate_ci._post_status(
                repository=REPOSITORY,
                head_sha=HEAD,
                payload={"state": "success", "context": "Pantheon canonical review gate"},
                backoff_seconds=0.01,
            )
        return run, sleep

    @staticmethod
    def _completed(returncode: int) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(args=["gh"], returncode=returncode, stdout="", stderr="")

    def test_succeeds_on_first_attempt_without_sleeping(self) -> None:
        run, sleep = self._run(side_effect=[self._completed(0)])
        self.assertEqual(run.call_count, 1)
        sleep.assert_not_called()

    def test_retries_after_transient_failures_then_succeeds(self) -> None:
        run, sleep = self._run(
            side_effect=[self._completed(1), self._completed(1), self._completed(0)]
        )
        self.assertEqual(run.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_backs_off_with_increasing_delay(self) -> None:
        _, sleep = self._run(
            side_effect=[self._completed(1), self._completed(1), self._completed(0)]
        )
        first_delay, second_delay = (call.args[0] for call in sleep.call_args_list)
        self.assertLess(first_delay, second_delay)

    def test_exhausting_all_attempts_raises_status_post_error_not_called_process_error(
        self,
    ) -> None:
        with (
            mock.patch.object(
                gate_ci.subprocess, "run", side_effect=[self._completed(1)] * 10
            ) as run,
            mock.patch.object(gate_ci.time, "sleep"),
        ):
            with self.assertRaises(gate_ci.StatusPostError):
                gate_ci._post_status(
                    repository=REPOSITORY,
                    head_sha=HEAD,
                    payload={"state": "success", "context": "Pantheon canonical review gate"},
                    attempts=4,
                    backoff_seconds=0.01,
                )
        self.assertEqual(run.call_count, 4)


class DefaultTagLookupTests(unittest.TestCase):
    """The one function in this module that actually shells out to `gh` --
    exercised with a mocked subprocess, not a live call."""

    def test_returns_mapping_on_success(self) -> None:
        ref = f"refs/tags/pantheon-review/approve/{HEAD}"
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=f'{{"ref": "{ref}"}}', stderr=""
        )
        with mock.patch("subprocess.run", return_value=completed):
            result = gate_ci.default_tag_lookup(REPOSITORY, ref)
        self.assertEqual(result, {"ref": ref})

    def test_returns_none_on_404(self) -> None:
        completed = subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="Not Found")
        with mock.patch("subprocess.run", return_value=completed):
            result = gate_ci.default_tag_lookup(REPOSITORY, "refs/tags/pantheon-review/approve/x")
        self.assertIsNone(result)

    def test_raises_on_non_404_failure(self) -> None:
        completed = subprocess.CompletedProcess(
            args=[], returncode=1, stdout="", stderr="Internal Server Error (HTTP 500)"
        )
        with mock.patch("subprocess.run", return_value=completed):
            with self.assertRaises(gate_ci.GitHubReviewBridgeError):
                gate_ci.default_tag_lookup(REPOSITORY, "refs/tags/pantheon-review/approve/x")

    def test_returns_malformed_payload_on_empty_stdout(self) -> None:
        completed = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        with mock.patch("subprocess.run", return_value=completed):
            result = gate_ci.default_tag_lookup(REPOSITORY, "refs/tags/pantheon-review/approve/x")
        self.assertIsInstance(result, gate_ci.MalformedPayload)
        self.assertEqual(result.raw, "")
        inspection = gate_ci.inspect_proof_tag(
            repository=REPOSITORY,
            ref="refs/tags/pantheon-review/approve/x",
            expected_head_sha=HEAD,
            lookup=lambda r, t: result,
        )
        self.assertEqual(inspection.status, "malformed")
        self.assertFalse(inspection.is_absent)

    def test_returns_malformed_payload_on_json_null(self) -> None:
        completed = subprocess.CompletedProcess(args=[], returncode=0, stdout="null", stderr="")
        with mock.patch("subprocess.run", return_value=completed):
            result = gate_ci.default_tag_lookup(REPOSITORY, "refs/tags/pantheon-review/approve/x")
        self.assertIsInstance(result, gate_ci.MalformedPayload)
        self.assertIsNone(result.raw)
        inspection = gate_ci.inspect_proof_tag(
            repository=REPOSITORY,
            ref="refs/tags/pantheon-review/approve/x",
            expected_head_sha=HEAD,
            lookup=lambda r, t: result,
        )
        self.assertEqual(inspection.status, "malformed")
        self.assertFalse(inspection.is_absent)

    def test_returns_list_on_json_array(self) -> None:
        completed = subprocess.CompletedProcess(args=[], returncode=0, stdout="[]", stderr="")
        with mock.patch("subprocess.run", return_value=completed):
            result = gate_ci.default_tag_lookup(REPOSITORY, "refs/tags/pantheon-review/approve/x")
        self.assertEqual(result, [])
        inspection = gate_ci.inspect_proof_tag(
            repository=REPOSITORY,
            ref="refs/tags/pantheon-review/approve/x",
            expected_head_sha=HEAD,
            lookup=lambda r, t: result,
        )
        self.assertEqual(inspection.status, "malformed")
        self.assertFalse(inspection.is_absent)


class InspectProofTagTests(unittest.TestCase):
    def test_confirmed_absent_when_lookup_returns_none(self) -> None:
        inspection = gate_ci.inspect_proof_tag(
            repository=REPOSITORY,
            ref="refs/tags/some-tag",
            expected_head_sha=HEAD,
            lookup=lambda r, t: None,
        )
        self.assertEqual(inspection.status, "confirmed_absent")
        self.assertTrue(inspection.is_absent)
        self.assertFalse(inspection.is_valid)

    def test_api_error_when_lookup_raises(self) -> None:
        def err_lookup(r, t):
            raise RuntimeError("API timeout")
        inspection = gate_ci.inspect_proof_tag(
            repository=REPOSITORY,
            ref="refs/tags/some-tag",
            expected_head_sha=HEAD,
            lookup=err_lookup,
        )
        self.assertEqual(inspection.status, "api_error")
        self.assertFalse(inspection.is_absent)
        self.assertFalse(inspection.is_valid)
        self.assertIn("API timeout", inspection.detail)

    def test_malformed_when_payload_not_mapping_or_missing_object(self) -> None:
        cases = [
            "not a mapping",
            {"ref": "refs/tags/some-tag"},
            {"ref": "refs/tags/some-tag", "object": None},
            {"ref": "refs/tags/some-tag", "object": {"sha": "bad_sha", "type": "commit"}},
            {"ref": "refs/tags/some-tag", "object": {"sha": HEAD, "type": "tree"}},
        ]
        for payload in cases:
            with self.subTest(payload=payload):
                inspection = gate_ci.inspect_proof_tag(
                    repository=REPOSITORY,
                    ref="refs/tags/some-tag",
                    expected_head_sha=HEAD,
                    lookup=lambda r, t: payload,
                )
                self.assertEqual(inspection.status, "malformed")
                self.assertFalse(inspection.is_valid)

    def test_valid_lightweight_commit_tag(self) -> None:
        payload = {"ref": "refs/tags/some-tag", "object": {"sha": HEAD, "type": "commit"}}
        inspection = gate_ci.inspect_proof_tag(
            repository=REPOSITORY,
            ref="refs/tags/some-tag",
            expected_head_sha=HEAD,
            lookup=lambda r, t: payload,
        )
        self.assertEqual(inspection.status, "valid")
        self.assertTrue(inspection.is_valid)
        self.assertEqual(inspection.target_sha, HEAD)

    def test_mismatched_commit_tag(self) -> None:
        other_sha = "c" * 40
        payload = {"ref": "refs/tags/some-tag", "object": {"sha": other_sha, "type": "commit"}}
        inspection = gate_ci.inspect_proof_tag(
            repository=REPOSITORY,
            ref="refs/tags/some-tag",
            expected_head_sha=HEAD,
            lookup=lambda r, t: payload,
        )
        self.assertEqual(inspection.status, "mismatched")
        self.assertFalse(inspection.is_valid)
        self.assertEqual(inspection.target_sha, other_sha)

    def test_valid_peeled_annotated_tag(self) -> None:
        tag_sha = "a" * 40
        table = {
            "refs/tags/some-tag": {"ref": "refs/tags/some-tag", "object": {"sha": tag_sha, "type": "tag"}},
            tag_sha: {"sha": tag_sha, "object": {"sha": HEAD, "type": "commit"}},
        }
        inspection = gate_ci.inspect_proof_tag(
            repository=REPOSITORY,
            ref="refs/tags/some-tag",
            expected_head_sha=HEAD,
            lookup=lambda r, t: table.get(t),
        )
        self.assertEqual(inspection.status, "valid")
        self.assertTrue(inspection.is_valid)
        self.assertEqual(inspection.target_sha, HEAD)


class WorkflowDispatchContractTests(unittest.TestCase):
    """SUP-REVIEW-GATE-DISPATCH-RETRIGGER-20260805: the bridge's dispatch call
    and the workflow's `workflow_dispatch` declaration are a cross-file
    contract that nothing else checks. A drifted workflow name or input
    name would prevent dispatch, and the dispatch is deliberately best-effort -- so the
    failure is silent, and approvals would quietly go back to sitting on a
    blocked PR. Pin both halves here."""

    workflow_path = Path(__file__).resolve().parents[2] / ".github/workflows/canonical-review-gate.yml"

    @classmethod
    def setUpClass(cls) -> None:
        import yaml

        cls.workflow = yaml.safe_load(cls.workflow_path.read_text())
        # PyYAML resolves the bare `on:` key to the boolean True.
        cls.triggers = cls.workflow.get(True, cls.workflow.get("on"))

    def test_bridge_constant_names_the_real_workflow(self) -> None:
        self.assertTrue(self.workflow_path.is_file())
        self.assertIn(
            self.workflow["name"],
            bridge.CANONICAL_REVIEW_GATE_WORKFLOW_NAMES,
        )

    def test_workflow_declares_the_dispatch_inputs_the_bridge_sends(self) -> None:
        declared = self.triggers["workflow_dispatch"]["inputs"]
        self.assertEqual(set(declared), {"head_ref", "head_sha"})
        for name, spec in declared.items():
            with self.subTest(input=name):
                self.assertTrue(spec.get("required"), f"{name} must be required")
                self.assertEqual(spec.get("type"), "string")

        runner = bridge_tests.FakeRunner()
        bridge.bridge_review_decision(
            repository=REPOSITORY,
            task_id="AUDIT-001",
            actor="Codex2",
            decision="approve",
            message="Exact-head review passed.",
            binding=bridge_tests.binding(),
            runner=runner,
        )
        self.assertEqual(len(runner.dispatches), 1)
        self.assertEqual(set(runner.dispatches[0]["inputs"]), set(declared))

    def test_pull_request_triggers_are_still_declared(self) -> None:
        """The dispatch path is additive: a normal push must still gate."""

        pull_request = self.triggers["pull_request"]
        self.assertEqual(
            set(pull_request["types"]),
            {"opened", "synchronize", "reopened", "ready_for_review", "labeled"},
        )

    def test_gate_step_prefers_dispatch_inputs_and_falls_back_to_the_pr(self) -> None:
        steps = self.workflow["jobs"]["gate"]["steps"]
        (gate_step,) = [step for step in steps if "env" in step]
        self.assertEqual(
            gate_step["env"]["HEAD_REF"],
            "${{ github.event.inputs.head_ref || github.event.pull_request.head.ref }}",
        )
        self.assertEqual(
            gate_step["env"]["HEAD_SHA"],
            "${{ github.event.inputs.head_sha || github.event.pull_request.head.sha }}",
        )
        self.assertEqual(
            gate_step["env"]["DELIVERY_CLASS"],
            "${{ contains(github.event.pull_request.labels.*.name, 'delivery:tooling') && 'tooling' || 'product' }}",
        )

    def test_publisher_job_does_not_collide_with_required_status_context(self) -> None:
        """The initial pre-review run publishes a failing required status.

        Its Actions check-run must have a different name so the later
        workflow_dispatch success status is not left competing with a stale
        same-name failure on the PR head.
        """

        gate_job = self.workflow["jobs"]["gate"]
        self.assertNotEqual(gate_job["name"], bridge.CANONICAL_REVIEW_CONTEXT)
        self.assertEqual(gate_job["name"], "Publish canonical review status")

        (gate_step,) = [step for step in gate_job["steps"] if "env" in step]
        self.assertIn('gate_rc=0', gate_step["run"])
        self.assertIn('|| gate_rc=$?', gate_step["run"])
        self.assertIn('if [[ "$gate_rc" -ne 0 && "$gate_rc" -ne 1 ]]', gate_step["run"])

    def test_concurrency_group_is_defined_for_a_dispatch_run(self) -> None:
        """On workflow_dispatch there is no `pull_request` context, so a group
        keyed only on the PR number would collapse every dispatch run into one
        shared group and cancel-in-progress would kill concurrent approvals."""

        self.assertEqual(
            self.workflow["concurrency"]["group"],
            "canonical-review-gate-"
            "${{ github.event.pull_request.number || github.event.inputs.head_sha }}",
        )

    def test_tooling_delivery_dispatches_branch_ci_without_affecting_product_prs(self) -> None:
        self.assertEqual(
            self.workflow["permissions"],
            {"contents": "read", "statuses": "write", "actions": "write"},
        )
        (gate_step,) = [step for step in self.workflow["jobs"]["gate"]["steps"] if "env" in step]
        self.assertEqual(gate_step["env"]["EVENT_NAME"], "${{ github.event_name }}")
        self.assertEqual(
            gate_step["env"]["PR_NUMBER"], "${{ github.event.pull_request.number || '' }}"
        )
        self.assertEqual(
            gate_step["env"]["BASE_REF"], "${{ github.event.pull_request.base.ref || 'dev' }}"
        )
        self.assertIn(
            '"$EVENT_NAME" == "pull_request" && "$DELIVERY_CLASS" == "tooling" && "$BASE_REF" == "dev"',
            gate_step["run"],
        )
        self.assertIn("python3 scripts/git/github_review_bridge.py dispatch-full-ci", gate_step["run"])
        self.assertIn('--repository "$REPO"', gate_step["run"])
        self.assertIn('--pr "$PR_NUMBER"', gate_step["run"])
        self.assertIn('--head-sha "$HEAD_SHA"', gate_step["run"])
        self.assertIn('--head-branch "$HEAD_REF"', gate_step["run"])
        self.assertIn('--base "$BASE_REF"', gate_step["run"])
        self.assertNotIn("actions/workflows/branch-ci.yml/dispatches", gate_step["run"])

        # Simulate repeated labeled events calling the shared deduplicated helper,
        # including when the active run is 100m and 170m old.
        from datetime import datetime, timedelta, timezone

        runner = bridge_tests.FullCiDispatchAfterApprovalTests._FullCiFakeRunner()
        first = bridge.dispatch_branch_ci_if_needed(
            runner, repository=REPOSITORY, binding={**bridge_tests.binding(), "pr": 4269}
        )
        second = bridge.dispatch_branch_ci_if_needed(
            runner, repository=REPOSITORY, binding={**bridge_tests.binding(), "pr": 4269}
        )
        self.assertEqual(first.status, "dispatched_now")
        self.assertEqual(second.status, "dispatched")
        self.assertEqual(len(runner.branch_ci_dispatches), 1)

        for status, age_minutes in (("queued", 100), ("in_progress", 170)):
            runner.branch_ci_runs[0]["status"] = status
            runner.branch_ci_runs[0]["created_at"] = (
                datetime.now(timezone.utc) - timedelta(minutes=age_minutes)
            ).isoformat().replace("+00:00", "Z")
            repeated = bridge.dispatch_branch_ci_if_needed(
                runner, repository=REPOSITORY, binding={**bridge_tests.binding(), "pr": 4269}
            )
            self.assertEqual(repeated.status, "dispatched")
            self.assertEqual(len(runner.branch_ci_dispatches), 1)


if __name__ == "__main__":
    unittest.main()
