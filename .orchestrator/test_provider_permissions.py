from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import common
import permission_broker
import provider_permissions
from provider_permissions import ROOT, _verified_claude_hooks
from rewrite import provider_health, task_state_store


class ProviderPermissionsTest(unittest.TestCase):
    @staticmethod
    def _authoritative_broker_env(status_root: Path, event_log: Path) -> dict[str, str]:
        return {
            "PANTHEON_STATUS_ROOT": str(status_root),
            common.TASK_STATE_STORE_MODE_ENV: "authoritative",
            common.TASK_STATE_EVENT_LOG_ENV: str(event_log),
            common.CANONICAL_TASK_STATE_IDENTITY_ENV: json.dumps(
                common.canonical_task_state_identity_for_paths(
                    status_root=status_root,
                    event_log=event_log,
                ),
                sort_keys=True,
                separators=(",", ":"),
            ),
        }

    def test_verified_claude_hooks_follow_promoted_command_runtime(self) -> None:
        hooks = _verified_claude_hooks()
        for entries in hooks.values():
            command = entries[0]["hooks"][0]["command"]
            self.assertIn("${PANTHEON_COMMAND_ROOT:-", command)
            self.assertIn("/.orchestrator/permission_broker.py", command)
            self.assertTrue(command.startswith('python3 "'))

    def test_broker_runtime_config_separates_code_and_governance_roots(self) -> None:
        with tempfile.TemporaryDirectory(prefix="permission-broker-status-") as temp_dir:
            status_root = Path(temp_dir).resolve()
            event_log = status_root.parent / f"{status_root.name}-events.jsonl"
            immutable_config = {
                "paths": {
                    "status_file": "ai-status.json",
                    "state_file": ".orchestrator/state.json",
                    "approval_queue": ".orchestrator/approval-queue.json",
                },
                "permission_broker": {"allowed_workspace_roots": ["."]},
            }
            with (
                mock.patch.object(permission_broker, "load_config", return_value=immutable_config),
                mock.patch.dict(
                    os.environ,
                    self._authoritative_broker_env(status_root, event_log),
                    clear=False,
                ),
            ):
                config = permission_broker.load_broker_runtime_config()

            self.assertEqual(
                config["paths"]["state_file"],
                str(status_root / ".orchestrator" / "state.json"),
            )
            self.assertEqual(
                config["paths"]["approval_queue"],
                str(status_root / ".orchestrator" / "approval-queue.json"),
            )
            self.assertEqual(
                config["task_state_store"],
                {"mode": "authoritative", "event_log": str(event_log)},
            )
            self.assertEqual(
                config["permission_broker"],
                immutable_config["permission_broker"],
            )
            self.assertEqual(immutable_config["paths"]["state_file"], ".orchestrator/state.json")

    def test_broker_runtime_config_rejects_relative_status_root(self) -> None:
        with (
            mock.patch.object(permission_broker, "load_config", return_value={"paths": {}}),
            mock.patch.dict(
                os.environ,
                {"PANTHEON_STATUS_ROOT": "relative/status-root"},
                clear=False,
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "must be absolute"):
                permission_broker.load_broker_runtime_config()

    def test_broker_runtime_config_rejects_forged_task_state_identity(self) -> None:
        with tempfile.TemporaryDirectory(prefix="permission-broker-status-") as temp_dir:
            status_root = Path(temp_dir).resolve()
            event_log = status_root.parent / f"{status_root.name}-events.jsonl"
            env = self._authoritative_broker_env(status_root, event_log)
            env[common.CANONICAL_TASK_STATE_IDENTITY_ENV] = json.dumps(
                {"status_root": str(status_root)}
            )
            with (
                mock.patch.object(permission_broker, "load_config", return_value={"paths": {}}),
                mock.patch.dict(os.environ, env, clear=True),
            ):
                with self.assertRaisesRegex(RuntimeError, "identity mismatch"):
                    permission_broker.load_broker_runtime_config()

    def _evaluate_promoted_broker_process(
        self,
        *,
        canonical_generation: int = 7,
        target_kind: str = "exact",
    ) -> dict:
        with tempfile.TemporaryDirectory(prefix="permission-broker-process-") as temp_dir:
            temp_root = Path(temp_dir).resolve()
            status_root = temp_root / "coordination"
            workspace_root = temp_root / "worktrees" / "task-123"
            (status_root / ".orchestrator" / "worker-runtime").mkdir(parents=True, exist_ok=True)
            workspace_root.mkdir(parents=True)
            event_log = temp_root / "runtime" / "task-state-events-v2.jsonl"
            event_log.parent.mkdir()
            canonical_status = {
                "tasks": [
                    {
                        "id": "TASK-123",
                        "generation": canonical_generation,
                        "owner": "Claude",
                    }
                ]
            }
            (status_root / "ai-status.json").write_text(
                # This mutable projection is deliberately stale. An allow result
                # therefore proves the child loaded the authoritative journal.
                json.dumps(
                    {
                        "tasks": [
                            {"id": "TASK-123", "generation": 99, "owner": "Nobody"}
                        ]
                    }
                ),
                encoding="utf-8",
            )
            task_state_store.append_state_commit(
                event_log, canonical_status, source="permission-broker-process-test"
            )
            runtime_worker = {
                "run_id": "run-123",
                "task_id": "TASK-123",
                "task_generation": 7,
                "agent_id": "claude",
                "status": "running",
                "lease_expires_at": (
                    datetime.now(timezone.utc) + timedelta(days=1)
                ).isoformat(),
                "workspace_mode": "isolated_worktree",
                "workspace_path": str(workspace_root),
                "queue_event_id": "evt-run-123",
            }
            (status_root / ".orchestrator" / "worker-runtime" / "state.json").write_text(
                json.dumps(
                    {
                        "version": 2,
                        "queue": {
                            "version": 2,
                            "events": {
                                "evt-run-123": {
                                    "status": "started",
                                    "intent": {
                                        "event_id": "evt-run-123",
                                        "task_id": "TASK-123",
                                    },
                                }
                            },
                        },
                        "workers": {"run-123": runtime_worker},
                    }
                ),
                encoding="utf-8",
            )
            if target_kind == "exact":
                target_path = workspace_root / "result.txt"
            elif target_kind == "sibling":
                target_path = workspace_root.parent / "task-456" / "result.txt"
            elif target_kind == "parent":
                target_path = workspace_root.parent / "result.txt"
            else:
                raise ValueError(f"unsupported target kind: {target_kind}")
            env = {
                **os.environ,
                **self._authoritative_broker_env(status_root, event_log),
                "ORCH_RUN_ID": "run-123",
                "ORCH_TASK_ID": "TASK-123",
                "ORCH_TASK_GENERATION": "7",
                "ORCH_AGENT_ID": "claude",
                "PANTHEON_WORKTREE_ROOT": str(workspace_root),
                "ORCH_WORKSPACE_PATH": str(workspace_root),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            completed = subprocess.run(
                [
                    "python3",
                    "-c",
                    (
                        "import json,permission_broker,sys;"
                        "config=permission_broker.load_broker_runtime_config();"
                        "assert config['paths']['status_file']==sys.argv[1];"
                        "assert config['task_state_store']=="
                        "{'mode':'authoritative','event_log':sys.argv[2]};"
                        "assert permission_broker.load_runtime_state(config)"
                        "['workers']['run-123']['task_generation']==7;"
                        "assert permission_broker.load_status(config)"
                        "['tasks'][0]['generation']==int(sys.argv[4]);"
                        "print(json.dumps(permission_broker.evaluate_tool_request("
                        "'Write',{'file_path':sys.argv[3]},config)))"
                    ),
                    str(status_root / "ai-status.json"),
                    str(event_log),
                    str(target_path),
                    str(canonical_generation),
                ],
                cwd=Path(permission_broker.__file__).resolve().parent,
                env=env,
                check=False,
                capture_output=True,
                text=True,
            )

            self.assertEqual(completed.returncode, 0, completed.stderr)
            return json.loads(completed.stdout)

    def test_promoted_broker_process_allows_exact_authoritative_lease(self) -> None:
        evaluation = self._evaluate_promoted_broker_process()

        self.assertEqual(evaluation["decision"], "allow", evaluation)
        self.assertEqual(evaluation["risk_class"], "repo_write")

    def test_promoted_broker_process_denies_stale_authoritative_generation(self) -> None:
        evaluation = self._evaluate_promoted_broker_process(canonical_generation=8)

        self.assertEqual(evaluation["decision"], "deny", evaluation)
        self.assertEqual(evaluation["risk_class"], "out_of_workspace")

    def test_promoted_broker_process_denies_sibling_of_authoritative_lease(self) -> None:
        evaluation = self._evaluate_promoted_broker_process(target_kind="sibling")

        self.assertEqual(evaluation["decision"], "deny", evaluation)
        self.assertEqual(evaluation["risk_class"], "out_of_workspace")

    def test_promoted_broker_process_denies_parent_of_authoritative_lease(self) -> None:
        evaluation = self._evaluate_promoted_broker_process(target_kind="parent")

        self.assertEqual(evaluation["decision"], "deny", evaluation)
        self.assertEqual(evaluation["risk_class"], "out_of_workspace")

    def test_toolsearch_is_auto_allowed(self) -> None:
        evaluation = permission_broker.evaluate_tool_request("ToolSearch", {}, {})

        self.assertEqual(evaluation["decision"], "allow")
        self.assertEqual(evaluation["risk_class"], "safe_read")

    def test_task_output_is_auto_allowed(self) -> None:
        # Regression for OPS-APPROVAL-BROKER-RISK-CLASS-001: TaskOutput
        # (polling a background sub-task's output) previously fell through
        # to risk_class=unknown and sat pending indefinitely, suspending
        # claude worker slots for hours.
        evaluation = permission_broker.evaluate_tool_request(
            "TaskOutput", {"task_id": "bg-1", "block": True, "timeout": 30000}, {}
        )

        self.assertEqual(evaluation["decision"], "allow")
        self.assertEqual(evaluation["risk_class"], "harness_orchestration_read")

    def test_harness_orchestration_read_tools_are_auto_allowed(self) -> None:
        for tool_name, tool_input in (
            ("TaskGet", {"taskId": "1"}),
            ("TaskList", {}),
            ("Monitor", {"description": "watch", "timeout_ms": 1000, "persistent": False}),
            ("CronList", {}),
        ):
            with self.subTest(tool_name=tool_name):
                evaluation = permission_broker.evaluate_tool_request(tool_name, tool_input, {})

                self.assertEqual(evaluation["decision"], "allow")
                self.assertEqual(evaluation["risk_class"], "harness_orchestration_read")

    def test_mutating_orchestration_tools_still_require_review(self) -> None:
        # Harness orchestration tools with real side effects (creating,
        # updating, or stopping a task) are intentionally NOT auto-allowed;
        # only read-only polling tools are.
        for tool_name in ("TaskCreate", "TaskUpdate", "TaskStop"):
            with self.subTest(tool_name=tool_name):
                evaluation = permission_broker.evaluate_tool_request(tool_name, {}, {})

                self.assertEqual(evaluation["decision"], "defer")
                self.assertEqual(evaluation["risk_class"], "unknown")

    def test_read_only_agent_explore_request_is_auto_allowed(self) -> None:
        evaluation = permission_broker.evaluate_tool_request(
            "Agent",
            {
                "description": "Verify KW-04/KW-05/CW-02 routes live",
                "prompt": "Explore the repo, grep route declarations, and report file paths plus line numbers.",
                "subagent_type": "Explore",
            },
            {},
        )

        self.assertEqual(evaluation["decision"], "allow")
        self.assertEqual(evaluation["risk_class"], "safe_read")

    def test_read_only_agent_explore_request_allows_execute_plans_repo_path(self) -> None:
        evaluation = permission_broker.evaluate_tool_request(
            "Agent",
            {
                "description": "Explore execute-plans repo BFF structure",
                "prompt": (
                    "Explore the repository at /home/lupin/code/execute-plans and give me the "
                    "directory tree under src/lib/bff/, existing BFF files, package.json, and "
                    "TypeScript config files. List findings only."
                ),
                "subagent_type": "Explore",
            },
            {},
        )

        self.assertEqual(evaluation["decision"], "allow")
        self.assertEqual(evaluation["risk_class"], "safe_read")

    def test_read_only_agent_explore_request_allows_safe_git_inspection(self) -> None:
        evaluation = permission_broker.evaluate_tool_request(
            "Agent",
            {
                "description": "Deep check task board and push status",
                "prompt": (
                    "Audit the task board. Run `git status` and `git log --oneline -20`, "
                    "then report the current branch state."
                ),
                "subagent_type": "Explore",
            },
            {},
        )

        self.assertEqual(evaluation["decision"], "allow")
        self.assertEqual(evaluation["risk_class"], "safe_read")

    def test_read_only_agent_code_review_subagent_type_is_auto_allowed(self) -> None:
        # Regression for OPS-APPROVAL-BROKER-RISK-CLASS-001: a spawned
        # code-review subagent request (subagent_type="code-review") was
        # denied/deferred as risk_class=unknown because the exact-match
        # SAFE_AGENT_SUBAGENT_TYPES set only contained "review", not the
        # hyphenated "code-review" variant actually used to spawn review
        # subagents.
        evaluation = permission_broker.evaluate_tool_request(
            "Agent",
            {
                "description": "Independent code review of the current diff",
                "prompt": "Review the pending diff for correctness bugs and report findings.",
                "subagent_type": "code-review",
            },
            {},
        )

        self.assertEqual(evaluation["decision"], "allow")
        self.assertEqual(evaluation["risk_class"], "safe_read")

    def test_incident_general_purpose_read_only_agent_request_is_auto_allowed(self) -> None:
        # Direct shape of apr-20260717T190756Z-4b4e5586: the actual
        # incident used subagent_type="general-purpose" and read-only review
        # wording with negated unsafe phrases ("Do not fix", "do not edit").
        # Those negations must not make the request look mutating.
        evaluation = permission_broker.evaluate_tool_request(
            "Agent",
            {
                "description": "Review activity reader hardening code",
                "prompt": (
                    "You are doing an independent correctness/security review of a merged "
                    "change in the pantheon repo, already checked out at the relevant "
                    "commit on top of a merge of origin/dev. Files to actually read in "
                    "full and reason about: .orchestrator/common.py and "
                    ".orchestrator/test_common.py. Your job: find REAL "
                    "correctness/security bugs or gaps between what's claimed and what's "
                    "actually implemented - not style nits. Report back with confirmed "
                    "findings and things you checked. Do not fix anything - this is "
                    "read-only review, do not edit files."
                ),
                "subagent_type": "general-purpose",
                "run_in_background": False,
            },
            {},
        )

        self.assertEqual(evaluation["decision"], "allow")
        self.assertEqual(evaluation["risk_class"], "safe_read")

    def test_mutating_agent_request_still_requires_review(self) -> None:
        evaluation = permission_broker.evaluate_tool_request(
            "Agent",
            {
                "description": "Implement missing routes",
                "prompt": "Explore the repo and edit the BFF to add the missing endpoints, then update tests.",
                "subagent_type": "Explore",
            },
            {},
        )

        self.assertEqual(evaluation["decision"], "defer")
        self.assertEqual(evaluation["risk_class"], "unknown")

    def test_mutating_agent_request_with_negated_edit_still_requires_review(self) -> None:
        evaluation = permission_broker.evaluate_tool_request(
            "Agent",
            {
                "description": "Review and repair tests",
                "prompt": (
                    "Do not edit files during the first pass. Then update the regression "
                    "tests, commit the fix, and report the result."
                ),
                "subagent_type": "general-purpose",
            },
            {},
        )

        self.assertEqual(evaluation["decision"], "defer")
        self.assertEqual(evaluation["risk_class"], "unknown")

    def test_edit_allows_configured_execute_plans_workspace_root(self) -> None:
        with (
            mock.patch("permission_broker.ROOT", Path("/home/lupin/code/pantheon")),
            mock.patch.dict(permission_broker.os.environ, {}, clear=True),
            mock.patch.object(permission_broker, "load_runtime_state") as runtime_loader,
        ):
            evaluation = permission_broker.evaluate_tool_request(
                "Edit",
                {"file_path": "/home/lupin/code/execute-plans/src/lib/bff/client.ts"},
                {
                    "permission_broker": {
                        "allowed_workspace_roots": ["../execute-plans"],
                    }
                },
            )

        self.assertEqual(evaluation["decision"], "allow")
        self.assertEqual(evaluation["risk_class"], "repo_write")
        runtime_loader.assert_not_called()

    def test_edit_allows_exact_active_leased_worktree_root(self) -> None:
        with tempfile.TemporaryDirectory(prefix="permission-broker-lease-") as temp_dir:
            temp_root = Path(temp_dir).resolve()
            repo_root = temp_root / "source" / "pantheon"
            workspace_root = temp_root / "worktrees" / "task-123"
            workspace_root.mkdir(parents=True)
            runtime_state = {
                "workers": {
                    "run-123": {
                        "run_id": "run-123",
                        "task_id": "TASK-123",
                        "task_generation": 2,
                        "agent_id": "claude_1",
                        "status": "running",
                        "lease_expires_at": (
                            datetime.now(timezone.utc) + timedelta(days=1)
                        ).isoformat(),
                        "workspace_mode": "isolated_worktree",
                        "workspace_path": str(workspace_root),
                    }
                }
            }
            env = {
                "ORCH_RUN_ID": "run-123",
                "ORCH_TASK_ID": "TASK-123",
                "ORCH_TASK_GENERATION": "999",
                "ORCH_AGENT_ID": "claude-1",
                "PANTHEON_WORKTREE_ROOT": str(workspace_root),
                "ORCH_WORKSPACE_PATH": str(workspace_root),
            }

            with (
                mock.patch("permission_broker.ROOT", repo_root),
                mock.patch.dict(permission_broker.os.environ, env, clear=True),
                mock.patch.object(
                    permission_broker,
                    "load_runtime_state",
                    return_value=runtime_state,
                ),
                mock.patch.object(
                    permission_broker,
                    "load_status",
                    return_value={
                        "tasks": [
                            {
                                "id": "TASK-123",
                                "generation": 2,
                                "owner": "Claude-1",
                            }
                        ]
                    },
                ),
            ):
                evaluation = permission_broker.evaluate_tool_request(
                    "Edit",
                    {"file_path": str(workspace_root / "src" / "module.py")},
                    {},
                )
                allowed_roots = permission_broker._allowed_workspace_roots({})

            self.assertEqual(evaluation["decision"], "allow")
            self.assertEqual(evaluation["risk_class"], "repo_write")
            self.assertIn(workspace_root, allowed_roots)
            self.assertNotIn(workspace_root.parent, allowed_roots)

    def test_edit_denies_stale_worker_generation_after_reassignment(self) -> None:
        with tempfile.TemporaryDirectory(prefix="permission-broker-generation-") as temp_dir:
            temp_root = Path(temp_dir).resolve()
            repo_root = temp_root / "source" / "pantheon"
            workspace_root = temp_root / "worktrees" / "task-123"
            workspace_root.mkdir(parents=True)
            runtime_state = {
                "workers": {
                    "run-123": {
                        "run_id": "run-123",
                        "task_id": "TASK-123",
                        "task_generation": 1,
                        "agent_id": "claude",
                        "status": "running",
                        "lease_expires_at": (
                            datetime.now(timezone.utc) + timedelta(days=1)
                        ).isoformat(),
                        "workspace_mode": "isolated_worktree",
                        "workspace_path": str(workspace_root),
                    }
                }
            }
            env = {
                "ORCH_RUN_ID": "run-123",
                "ORCH_TASK_ID": "TASK-123",
                # Worker-provided launch context cannot replace canonical
                # worker/task generation binding after reassignment.
                "ORCH_TASK_GENERATION": "2",
                "ORCH_AGENT_ID": "claude",
                "PANTHEON_WORKTREE_ROOT": str(workspace_root),
                "ORCH_WORKSPACE_PATH": str(workspace_root),
            }

            with (
                mock.patch("permission_broker.ROOT", repo_root),
                mock.patch.dict(permission_broker.os.environ, env, clear=True),
                mock.patch.object(
                    permission_broker,
                    "load_runtime_state",
                    return_value=runtime_state,
                ),
                mock.patch.object(
                    permission_broker,
                    "load_status",
                    return_value={
                        "tasks": [
                            {
                                "id": "TASK-123",
                                "generation": 2,
                                "owner": "Claude",
                            }
                        ]
                    },
                ),
            ):
                evaluation = permission_broker.evaluate_tool_request(
                    "Edit",
                    {"file_path": str(workspace_root / "src" / "module.py")},
                    {},
                )

            self.assertEqual(evaluation["decision"], "deny")
            self.assertEqual(evaluation["risk_class"], "out_of_workspace")

    def test_leased_root_loads_runtime_state_from_rebound_status_root(self) -> None:
        with tempfile.TemporaryDirectory(prefix="permission-broker-status-") as temp_dir:
            status_root = Path(temp_dir).resolve()
            workspace_root = status_root / "worktrees" / "task-123"
            workspace_root.mkdir(parents=True)
            runtime_state = {
                "workers": {
                    "run-123": {
                        "run_id": "run-123",
                        "task_id": "TASK-123",
                        "task_generation": 4,
                        "agent_id": "claude",
                        "status": "running",
                        "lease_expires_at": (
                            datetime.now(timezone.utc) + timedelta(days=1)
                        ).isoformat(),
                        "workspace_mode": "isolated_worktree",
                        "workspace_path": str(workspace_root),
                    }
                }
            }
            immutable_config = {
                "paths": {"state_file": ".orchestrator/worker-runtime/state.json"},
            }
            status_state = {
                "tasks": [
                    {
                        "id": "TASK-123",
                        "generation": 4,
                        "owner": "Claude",
                    }
                ]
            }
            event_log = status_root.parent / f"{status_root.name}-events.jsonl"
            env = {
                **self._authoritative_broker_env(status_root, event_log),
                "ORCH_RUN_ID": "run-123",
                "ORCH_TASK_ID": "TASK-123",
                "ORCH_AGENT_ID": "claude",
                "PANTHEON_WORKTREE_ROOT": str(workspace_root),
                "ORCH_WORKSPACE_PATH": str(workspace_root),
            }
            runtime_configs: list[dict] = []
            status_configs: list[dict] = []

            def load_runtime(config: dict) -> dict:
                runtime_configs.append(config)
                return runtime_state

            def load_canonical_status(config: dict) -> dict:
                status_configs.append(config)
                return status_state

            with (
                mock.patch.object(
                    permission_broker,
                    "load_config",
                    return_value=immutable_config,
                ),
                mock.patch.dict(permission_broker.os.environ, env, clear=True),
                mock.patch.object(
                    permission_broker,
                    "load_runtime_state",
                    side_effect=load_runtime,
                ),
                mock.patch.object(
                    permission_broker,
                    "load_status",
                    side_effect=load_canonical_status,
                ),
            ):
                allowed_roots = permission_broker._allowed_workspace_roots()

            self.assertEqual(len(runtime_configs), 1)
            self.assertEqual(len(status_configs), 1)
            self.assertEqual(
                runtime_configs[0]["paths"]["state_file"],
                str(status_root / ".orchestrator" / "worker-runtime" / "state.json"),
            )
            self.assertEqual(
                status_configs[0]["paths"]["status_file"],
                str(status_root / "ai-status.json"),
            )
            self.assertIn(workspace_root, allowed_roots)

    def test_edit_denies_worktrees_parent_outside_exact_active_lease(self) -> None:
        with tempfile.TemporaryDirectory(prefix="permission-broker-lease-") as temp_dir:
            temp_root = Path(temp_dir).resolve()
            repo_root = temp_root / "source" / "pantheon"
            workspace_root = temp_root / "worktrees" / "task-123"
            workspace_root.mkdir(parents=True)
            worker = {
                "run_id": "run-123",
                "task_id": "TASK-123",
                "task_generation": 1,
                "agent_id": "claude",
                "status": "running",
                "lease_expires_at": (
                    datetime.now(timezone.utc) + timedelta(days=1)
                ).isoformat(),
                "workspace_mode": "isolated_worktree",
                "workspace_path": str(workspace_root),
            }
            env = {
                "ORCH_RUN_ID": "run-123",
                "ORCH_TASK_ID": "TASK-123",
                "ORCH_AGENT_ID": "claude",
                "PANTHEON_WORKTREE_ROOT": str(workspace_root),
                "ORCH_WORKSPACE_PATH": str(workspace_root),
            }

            with (
                mock.patch("permission_broker.ROOT", repo_root),
                mock.patch.dict(permission_broker.os.environ, env, clear=True),
                mock.patch.object(
                    permission_broker,
                    "load_runtime_state",
                    return_value={"workers": {"run-123": worker}},
                ),
                mock.patch.object(
                    permission_broker,
                    "load_status",
                    return_value={
                        "tasks": [
                            {
                                "id": "TASK-123",
                                "generation": 1,
                                "owner": "Claude",
                            }
                        ]
                    },
                ),
            ):
                evaluation = permission_broker.evaluate_tool_request(
                    "Edit",
                    {"file_path": str(workspace_root.parent / "other-task" / "file.py")},
                    {},
                )

            self.assertEqual(evaluation["decision"], "deny")
            self.assertEqual(evaluation["risk_class"], "out_of_workspace")

    def test_edit_denies_unbound_mismatched_stale_or_non_running_lease(self) -> None:
        with tempfile.TemporaryDirectory(prefix="permission-broker-lease-") as temp_dir:
            temp_root = Path(temp_dir).resolve()
            repo_root = temp_root / "source" / "pantheon"
            workspace_root = temp_root / "worktrees" / "task-123"
            other_workspace = temp_root / "worktrees" / "other-task"
            workspace_root.mkdir(parents=True)
            other_workspace.mkdir(parents=True)
            future_expiry = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
            base_env = {
                "ORCH_RUN_ID": "run-123",
                "ORCH_TASK_ID": "TASK-123",
                "ORCH_AGENT_ID": "claude",
                "PANTHEON_WORKTREE_ROOT": str(workspace_root),
                "ORCH_WORKSPACE_PATH": str(workspace_root),
            }
            base_worker = {
                "run_id": "run-123",
                "task_id": "TASK-123",
                "task_generation": 3,
                "agent_id": "claude",
                "status": "running",
                "lease_expires_at": future_expiry,
                "workspace_mode": "isolated_worktree",
                "workspace_path": str(workspace_root),
            }
            base_task = {
                "id": "TASK-123",
                "generation": 3,
                "owner": "Claude",
            }
            cases = (
                ("missing workspace env", {"ORCH_WORKSPACE_PATH": ""}, {}, {}, True),
                (
                    "workspace env disagreement",
                    {"ORCH_WORKSPACE_PATH": str(other_workspace)},
                    {},
                    {},
                    True,
                ),
                ("unleased run", {}, {}, {}, False),
                ("mismatched run record", {}, {"run_id": "run-other"}, {}, True),
                ("mismatched task", {}, {"task_id": "TASK-OTHER"}, {}, True),
                ("mismatched agent", {}, {"agent_id": "claude2"}, {}, True),
                ("canonical owner mismatch", {}, {}, {"owner": "Human/Ops"}, True),
                ("non-running worker", {}, {"status": "completed"}, {}, True),
                (
                    "stale lease",
                    {},
                    {
                        "lease_expires_at": (
                            datetime.now(timezone.utc) - timedelta(seconds=1)
                        ).isoformat()
                    },
                    {},
                    True,
                ),
                ("shared workspace", {}, {"workspace_mode": "shared"}, {}, True),
                (
                    "worker workspace mismatch",
                    {},
                    {"workspace_path": str(other_workspace)},
                    {},
                    True,
                ),
            )

            for label, env_updates, worker_updates, task_updates, include_worker in cases:
                with self.subTest(label=label):
                    env = {**base_env, **env_updates}
                    worker = {**base_worker, **worker_updates}
                    task = {**base_task, **task_updates}
                    workers = {"run-123": worker} if include_worker else {}
                    with (
                        mock.patch("permission_broker.ROOT", repo_root),
                        mock.patch.dict(permission_broker.os.environ, env, clear=True),
                        mock.patch.object(
                            permission_broker,
                            "load_runtime_state",
                            return_value={"workers": workers},
                        ),
                        mock.patch.object(
                            permission_broker,
                            "load_status",
                            return_value={"tasks": [task]},
                        ),
                    ):
                        evaluation = permission_broker.evaluate_tool_request(
                            "Edit",
                            {"file_path": str(workspace_root / "src" / "module.py")},
                            {},
                        )

                    self.assertEqual(evaluation["decision"], "deny")
                    self.assertEqual(evaluation["risk_class"], "out_of_workspace")

    def test_edit_outside_configured_workspace_roots_is_denied(self) -> None:
        with mock.patch("permission_broker.ROOT", Path("/home/lupin/code/pantheon")):
            evaluation = permission_broker.evaluate_tool_request(
                "Edit",
                {"file_path": "/tmp/outside.ts"},
                {
                    "permission_broker": {
                        "allowed_workspace_roots": ["../execute-plans"],
                    }
                },
            )

        self.assertEqual(evaluation["decision"], "deny")
        self.assertEqual(evaluation["risk_class"], "out_of_workspace")

    def test_agent_execute_command_request_still_requires_review(self) -> None:
        evaluation = permission_broker.evaluate_tool_request(
            "Agent",
            {
                "description": "Explore repo and execute command checks",
                "prompt": "Run shell probes and execute commands to inspect package scripts.",
                "subagent_type": "Explore",
            },
            {},
        )

        self.assertEqual(evaluation["decision"], "defer")
        self.assertEqual(evaluation["risk_class"], "unknown")

    def test_workspace_mkdir_is_auto_allowed(self) -> None:
        command = f"mkdir -p {ROOT / 'tmp' / 'worker-artifacts'}"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_module_unittest_is_auto_allowed(self) -> None:
        command = "python3 -m unittest services.execution.test_artifact_loader 2>&1"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_module_pytest_is_auto_allowed(self) -> None:
        command = (
            "python3 -m pytest services/control-plane/governance/test_capital_pool.py "
            "services/control-plane/governance/test_persona_capital_binding.py -v 2>&1 | head -80"
        )

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_apt_get_python3_pytest_install_is_auto_allowed(self) -> None:
        command = "apt-get install -y python3-pytest 2>&1 | tail -5"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_python_module_pip_pytest_install_and_verify_is_auto_allowed(self) -> None:
        command = "python3 -m pip install pytest --user --quiet 2>&1 | tail -5 && python3 -m pytest --version"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_python_module_test_dependency_install_and_verify_is_auto_allowed(self) -> None:
        command = (
            "pip install pytest fastapi httpx pydantic --quiet 2>&1 | tail -5 && "
            "python3 -m pytest services/governance/test_governance_api.py -v 2>&1"
        )

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_semicolon_split_test_dependency_install_and_verify_is_auto_allowed(self) -> None:
        command = (
            "python3 -m pip install -q fastapi pydantic httpx pytest 2>/dev/null; "
            "python3 -m pytest test_governance_api.py -v 2>&1 | tail -60"
        )

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_pip3_anyio_test_dependency_install_is_auto_allowed(self) -> None:
        command = "pip3 install -q fastapi pydantic httpx pytest anyio 2>&1 | tail -5"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_pip3_pytest_install_is_auto_allowed(self) -> None:
        command = "pip3 install pytest -q 2>&1 | tail -3"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_repo_git_add_directory_is_auto_allowed(self) -> None:
        command = "git add services/governance/"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_repo_git_add_then_status_is_auto_allowed(self) -> None:
        command = (
            "git add services/control-plane/bff/read_store.py "
            "services/control-plane/bff/main.py "
            "services/control-plane/bff/test_consultation_surfaces.py && "
            "git status --short"
        )

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_git_add_dot_still_requires_review(self) -> None:
        command = "git add ."

        self.assertEqual(permission_broker.classify_command(command), "defer")

    def test_repo_git_commit_with_heredoc_message_is_auto_allowed(self) -> None:
        command = """git commit -m "$(cat <<'EOF'
BP5-SVC-014: realize consultation read surfaces CS-01 to CS-06

Adds the missing consultation BFF surfaces.
EOF
)\""""

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_repo_git_add_then_heredoc_commit_with_stderr_merge_is_auto_allowed(self) -> None:
        command = """git add docs/operations/postgres-cutoff-wave3-runbook.md && git commit -m "$(cat <<'EOF'
SVC-BLUEPRINT-POSTGRES-CUTOFF-WAVE3: owner closeout finalization

Add closeout verification section to runbook.

LLM-Agent: Claude
Task-ID: SVC-BLUEPRINT-POSTGRES-CUTOFF-WAVE3
Reviewer: Codex
EOF
)\" 2>&1"""

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_repo_git_push_without_force_is_auto_allowed(self) -> None:
        command = "git push origin feature/bp5-svc-014"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_git_submodule_status_is_auto_allowed(self) -> None:
        command = "git submodule status lean 2>/dev/null"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_docker_read_checks_are_auto_allowed(self) -> None:
        command = "docker ps 2>/dev/null | head -5; docker images 2>/dev/null | head -10"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_docker_exec_python_import_probe_is_auto_allowed(self) -> None:
        command = (
            "docker exec pantheon-control-plane-router-1 "
            "python3 -c \"import pytest, fastapi, pydantic, httpx; print('all ok')\" 2>&1"
        )

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_docker_compose_config_is_auto_allowed(self) -> None:
        command = "docker compose -f docker-compose.control.yml config --quiet 2>&1"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_docker_compose_config_with_env_file_is_auto_allowed(self) -> None:
        command = (
            "docker compose --env-file env/prod-control.env.example "
            "-f docker-compose.control.yml config --quiet 2>&1"
        )

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_docker_compose_config_with_echo_ok_is_auto_allowed(self) -> None:
        command = 'docker compose -f docker-compose.control.yml config --quiet 2>&1 && echo "OK"'

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_docker_compose_ps_with_project_flag_is_auto_allowed(self) -> None:
        command = "docker compose -p pantheon ps 2>&1 | grep -i source-ingest"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_docker_compose_images_with_project_flag_is_auto_allowed(self) -> None:
        command = "docker compose --project-name pantheon images 2>&1"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_docker_compose_ps_project_flag_chained_and_piped_is_auto_allowed(self) -> None:
        command = (
            'docker compose -p pantheon ps 2>&1 | grep -i source-ingest; echo ---; '
            'docker compose -p pantheon ps 2>&1 | grep -iE "distill|alpha-replication"'
        )

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_docker_compose_up_with_project_flag_still_requires_review(self) -> None:
        command = "docker compose -p pantheon up -d"

        self.assertEqual(permission_broker.classify_command(command), "defer")

    def test_docker_compose_ps_rejects_option_shaped_project_value(self) -> None:
        command = "docker compose -p --file ps"

        self.assertEqual(permission_broker.classify_command(command), "defer")

    def test_docker_compose_up_still_requires_review(self) -> None:
        command = "docker compose -f docker-compose.control.yml up -d"

        self.assertEqual(permission_broker.classify_command(command), "defer")

    def test_docker_compose_up_with_echo_ok_still_requires_review(self) -> None:
        command = 'docker compose -f docker-compose.control.yml up -d && echo "OK"'

        self.assertEqual(permission_broker.classify_command(command), "defer")

    def test_docker_compose_config_rejects_option_shaped_file_value(self) -> None:
        command = "docker compose -f --env-file config --quiet"

        self.assertEqual(permission_broker.classify_command(command), "defer")

    def test_mixed_safe_and_mutating_docker_chain_still_requires_review(self) -> None:
        command = "docker ps 2>/dev/null | head -5; docker rm -f pantheon-control-plane-router-1"

        self.assertEqual(permission_broker.classify_command(command), "defer")

    def test_docker_exec_python_write_probe_still_requires_review(self) -> None:
        command = (
            "docker exec pantheon-control-plane-router-1 "
            "python3 -c \"import pathlib; pathlib.Path('/tmp/x').write_text('bad')\" 2>&1"
        )

        self.assertEqual(permission_broker.classify_command(command), "defer")

    def test_start_dashboard_tunnel_script_requires_review(self) -> None:
        command = "bash scripts/start_dashboard_tunnel.sh"

        self.assertEqual(permission_broker.classify_command(command), "defer")

    def test_start_dashboard_tunnel_script_with_path_requires_review(self) -> None:
        command = f"bash {ROOT / 'scripts' / 'start_dashboard_tunnel.sh'}"

        self.assertEqual(permission_broker.classify_command(command), "defer")

    def test_cloudflared_tunnel_invocation_requires_review(self) -> None:
        command = "cloudflared tunnel --url http://127.0.0.1:4180"

        self.assertEqual(permission_broker.classify_command(command), "defer")

    def test_package_inventory_probe_is_auto_allowed(self) -> None:
        command = (
            'apt list --installed 2>/dev/null | grep -i pip; '
            'find /usr/local/bin /usr/bin -name "pip*" 2>/dev/null; '
            'find /usr/local/lib /usr/lib -name "pip" -type d 2>/dev/null | head -5'
        )

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_other_apt_get_install_still_requires_review(self) -> None:
        command = "apt-get install -y ripgrep 2>&1 | tail -5"

        self.assertEqual(permission_broker.classify_command(command), "defer")

    def test_other_pip_install_still_requires_review(self) -> None:
        command = "python3 -m pip install requests --user --quiet 2>&1 | tail -5"

        self.assertEqual(permission_broker.classify_command(command), "defer")

    def test_non_whitelisted_test_dependency_install_still_requires_review(self) -> None:
        command = "pip install pytest requests --quiet 2>&1 | tail -5 && python3 -m pytest --version"

        self.assertEqual(permission_broker.classify_command(command), "defer")

    def test_npm_test_is_auto_allowed(self) -> None:
        command = "npm test -- --runInBand"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_cargo_test_is_auto_allowed(self) -> None:
        command = "cargo test --lib -- --nocapture"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_go_test_is_auto_allowed(self) -> None:
        command = "go test ./... -run TestApprovalBroker"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_named_smoke_test_is_auto_allowed(self) -> None:
        command = "python3 services/execution/smoke_test_artifact_loader.py 2>&1"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_status_sync_with_quoted_env_value_is_auto_allowed(self) -> None:
        command = (
            'AI_NAME=Claude REVIEW_NOTES_ZH="審查通過：全部測試通過。" '
            'python3 scripts/ai_status.py approve EX-001 "Review approved by Claude."'
        )

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_status_sync_with_absolute_workspace_path_is_auto_allowed(self) -> None:
        command = (
            f'AI_NAME=Claude python3 {ROOT / "scripts" / "ai_status.py"} '
            'progress EV-002 "Resubmitting for review." 2>&1'
        )

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_status_sync_help_via_cd_is_auto_allowed(self) -> None:
        command = f"cd {ROOT} && python3 scripts/ai_status.py --help 2>&1 | head -40"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_status_sync_shell_wrapper_via_cd_is_auto_allowed(self) -> None:
        command = f"cd {ROOT} && bash scripts/ai-status.sh sync"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_auto_worker_stale_status_runtime_is_denied(self) -> None:
        command = (
            "cd /home/lupin/code/pantheon && AI_NAME=Claude timeout 30 "
            "python3 scripts/ai_status.py note OPS-1 'review result' 2>&1"
        )
        env = {
            "ORCH_RUN_ID": "claude-2-run",
            "ORCH_TASK_ID": "OPS-1",
            "PANTHEON_COMMAND_ROOT": "/home/lupin/pantheon-ci-deploy/dev-root",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            evaluation = permission_broker.evaluate_tool_request(
                "Bash", {"command": command}, {}
            )

        self.assertEqual(evaluation["decision"], "deny")
        self.assertEqual(
            evaluation["risk_class"], "stale_status_command_runtime"
        )
        self.assertIn("PANTHEON_COMMAND_ROOT", evaluation["reason"])

    def test_auto_worker_pinned_status_runtime_is_allowed(self) -> None:
        command = (
            "AI_NAME=Claude timeout 30 python3 "
            "$PANTHEON_COMMAND_ROOT/scripts/ai_status.py note OPS-1 "
            "'review result' 2>&1"
        )
        env = {
            "ORCH_RUN_ID": "claude-2-run",
            "ORCH_TASK_ID": "OPS-1",
            "PANTHEON_COMMAND_ROOT": "/home/lupin/pantheon-ci-deploy/dev-root",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            evaluation = permission_broker.evaluate_tool_request(
                "Bash", {"command": command}, {}
            )

        self.assertEqual(evaluation["decision"], "allow")
        self.assertEqual(evaluation["risk_class"], "safe_bash")

    def test_non_worker_status_command_remains_allowed(self) -> None:
        command = "python3 scripts/ai_status.py note OPS-1 'local operator note'"
        with mock.patch.dict(os.environ, {}, clear=True):
            evaluation = permission_broker.evaluate_tool_request(
                "Bash", {"command": command}, {}
            )

        self.assertEqual(evaluation["decision"], "allow")

    def test_permission_broker_uses_provider_specific_rule_default_mode(self) -> None:
        config = {
            "providers": {
                "claude2": {
                    "delivery_mode": "claude_cli",
                    "approval": {"rule_default_mode": "auto"},
                }
            }
        }

        with mock.patch.dict(os.environ, {"ORCH_PROVIDER": "claude2"}, clear=False):
            evaluation = permission_broker.evaluate_tool_request("Read", {}, config)

        self.assertEqual(evaluation["policy_default_mode"], "auto")

    def test_provider_capabilities_include_custom_claude_cli_provider(self) -> None:
        config = {
            "paths": {
                "status_file": ".orchestrator/ai-status.json",
                "activity_log": "ai-activity-log.jsonl",
                "current_work": "current-work.md",
                "dashboard": "dashboard-bundle.json",
                "claude_mcp_config": ".orchestrator/claude-approval-broker.mcp.json",
            },
            "agents": {},
            "providers": {
                "claude": {
                    "delivery_mode": "claude_cli",
                    "runtime": {"cli": "claude"},
                },
                "claude2": {
                    "delivery_mode": "claude_cli",
                    "runtime": {"cli": "claude", "home": "~/.claude2"},
                },
                "gemini": {},
                "codex": {},
                "copilot": {},
            },
        }

        def fake_find_extension(prefix: str) -> tuple[Path | None, str | None]:
            if prefix == "anthropic.claude-code":
                return Path("/tmp/anthropic.claude-code-2.1.118"), "2.1.118"
            return None, None

        def fake_claude_auth_ready(
            binary: str | None,
            *,
            env: dict[str, str] | None = None,
            refresh_if_needed: bool = True,
            account_lock_key: str | None = None,
            auth_status_payload: dict[str, object] | None = None,
        ) -> bool:
            home = str((env or {}).get("HOME") or "")
            return bool(binary) and home.endswith(".claude2")

        with (
            mock.patch.object(provider_permissions, "_code_cli_info", return_value={}),
            mock.patch.object(provider_permissions, "_workspace_settings", return_value={}),
            mock.patch.object(provider_permissions, "_find_extension", side_effect=fake_find_extension),
            mock.patch.object(provider_permissions, "_claude_local_settings", return_value={"permissions": {"defaultMode": "acceptEdits"}}),
            mock.patch.object(provider_permissions, "_gemini_settings", return_value={}),
            mock.patch.object(provider_permissions, "_custom_agents_info", return_value={}),
            mock.patch.object(provider_permissions, "_relevant_extensions", return_value=[]),
            mock.patch.object(
                provider_permissions,
                "desired_workspace_settings",
                return_value={
                    "claudeCode.initialPermissionMode": "acceptEdits",
                    "claudeCode.allowDangerouslySkipPermissions": False,
                    "geminicodeassist.agentYoloMode": False,
                    "github.copilot.chat.backgroundAgent.enabled": False,
                    "github.copilot.chat.cloudAgent.enabled": False,
                    "github.copilot.chat.claudeAgent.enabled": False,
                },
            ),
            mock.patch.object(
                provider_permissions,
                "desired_claude_local_settings",
                return_value={"permissions": {"defaultMode": "acceptEdits"}},
            ),
            mock.patch.object(
                provider_permissions,
                "desired_gemini_settings",
                return_value={
                    "general": {"defaultApprovalMode": "auto_edit"},
                    "security": {
                        "enablePermanentToolApproval": True,
                        "autoAddToPolicyByDefault": True,
                        "disableYoloMode": False,
                    },
                },
            ),
            mock.patch.object(
                provider_permissions,
                "command_exists",
                side_effect=lambda cmd: "/usr/bin/claude" if cmd == "claude" else None,
            ),
            mock.patch.object(provider_permissions, "claude_auth_ready", side_effect=fake_claude_auth_ready),
        ):
            report = provider_permissions.provider_capabilities(config)

        self.assertIn("claude2", report["providers"])
        self.assertNotIn("qwen", report["providers"])
        self.assertTrue(report["providers"]["claude2"]["auth_ready"])
        self.assertTrue(report["providers"]["claude2"]["supports_auto_approve"])
        self.assertEqual(report["providers"]["claude2"]["paths"]["home"], os.path.expanduser("~/.claude2"))

    def test_claude_home_without_config_dir_misses_flat_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            claude2_home = Path(tmpdir) / "claude2"
            claude2_home.mkdir()
            flat_credentials = claude2_home / ".credentials.json"
            flat_credentials.write_text('{"claudeAiOauth":{"accessToken":"test-token"}}', encoding="utf-8")

            resolved = provider_permissions.claude_credentials_path({"HOME": str(claude2_home)})

            self.assertEqual(resolved, claude2_home / ".claude" / ".credentials.json")
            self.assertTrue(flat_credentials.exists())
            self.assertFalse(resolved.exists())

    def test_source_config_keeps_claude_profiles_isolated(self) -> None:
        config = json.loads((Path(ROOT) / ".orchestrator" / "config.json").read_text(encoding="utf-8"))

        claude_runtime = config["providers"]["claude"]["runtime"]
        claude2_runtime = config["providers"]["claude2"]["runtime"]

        self.assertEqual(claude_runtime["env"]["CLAUDE_CONFIG_DIR"], "~/.claude1")
        self.assertEqual(claude2_runtime["home"], "~/.claude2")
        self.assertEqual(claude2_runtime["env"]["CLAUDE_CONFIG_DIR"], "~/.claude2")
        self.assertNotEqual(
            claude_runtime["env"]["CLAUDE_CONFIG_DIR"],
            claude2_runtime["env"]["CLAUDE_CONFIG_DIR"],
        )
        # ~/.claude is the operator's interactive profile; a worker sharing it
        # spends the operator's login and quota.
        for runtime in (claude_runtime, claude2_runtime):
            self.assertNotEqual(runtime["env"]["CLAUDE_CONFIG_DIR"], "~/.claude")

    def test_antigravity2_auth_probe_matches_antigravity_qualified_timeout(self) -> None:
        config = json.loads((Path(ROOT) / ".orchestrator" / "config.json").read_text(encoding="utf-8"))

        antigravity_probe_config = config["providers"]["antigravity"]["auth_probe"]
        antigravity2_probe_config = config["providers"]["antigravity2"]["auth_probe"]

        self.assertEqual(antigravity2_probe_config, antigravity_probe_config)
        self.assertEqual(antigravity2_probe_config["probe_timeout_seconds"], 120)
        self.assertEqual(antigravity2_probe_config["failed_probe_interval_seconds"], 60)

        antigravity_settings = provider_permissions._auth_probe_settings(config, "antigravity")
        antigravity2_settings = provider_permissions._auth_probe_settings(config, "antigravity2")

        self.assertEqual(antigravity2_settings["probe_timeout_seconds"], antigravity_settings["probe_timeout_seconds"])
        self.assertEqual(
            antigravity2_settings["failed_probe_interval_seconds"],
            antigravity_settings["failed_probe_interval_seconds"],
        )
        self.assertNotEqual(
            antigravity2_settings["probe_timeout_seconds"],
            provider_permissions.AUTH_PROBE_DEFAULT_TIMEOUT_SECONDS,
        )

        # Untouched providers keep resolving the plain global default.
        unconfigured_settings = provider_permissions._auth_probe_settings(config, "codex")
        self.assertEqual(
            unconfigured_settings["probe_timeout_seconds"],
            provider_permissions.AUTH_PROBE_DEFAULT_TIMEOUT_SECONDS,
        )

        # The explicit timeout does not merge the two provider lanes' distinct
        # credential homes or retry state.  The account ids are a separate,
        # deliberate statement about the upstream identity: see
        # test_live_antigravity_lanes_use_separate_upstream_accounts.
        antigravity_provider = config["providers"]["antigravity"]
        antigravity2_provider = config["providers"]["antigravity2"]
        self.assertNotEqual(
            antigravity_provider["antigravity"].get("home"),
            antigravity2_provider["antigravity"].get("home"),
        )
        self.assertEqual(antigravity_provider["retry"], antigravity2_provider["retry"])

    def test_live_antigravity_lanes_use_separate_upstream_accounts(self) -> None:
        """Each antigravity lane authenticates its own upstream Google account.

        Since 2026-12-10 the two credential homes hold different consumer
        identities, so quota exhaustion on one must not pause the other.
        ``account`` has to follow the real login: if both homes are ever logged
        in to one Google account again, declare one shared ``account`` here.
        Two accounts over one credential made recovery bounce tasks between
        lanes that were both exhausted.
        """
        config = json.loads((Path(ROOT) / ".orchestrator" / "config.json").read_text(encoding="utf-8"))

        antigravity_provider = config["providers"]["antigravity"]
        antigravity2_provider = config["providers"]["antigravity2"]

        self.assertNotEqual(antigravity_provider["account"], antigravity2_provider["account"])
        self.assertNotEqual(
            provider_permissions._antigravity_credential_group(config, "antigravity"),
            provider_permissions._antigravity_credential_group(config, "antigravity2"),
        )
        self.assertNotEqual(
            provider_permissions._antigravity_home(config, "antigravity"),
            provider_permissions._antigravity_home(config, "antigravity2"),
        )

    def test_configured_claude_probes_use_their_isolated_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            claude_config_dir = root / "claude-autoworker"
            claude2_config_dir = root / "claude2"
            claude_config_dir.mkdir()
            claude2_config_dir.mkdir()
            credential_payload = '{"claudeAiOauth":{"accessToken":"test-token"}}'
            (claude_config_dir / ".credentials.json").write_text(credential_payload, encoding="utf-8")
            (claude2_config_dir / ".credentials.json").write_text(credential_payload, encoding="utf-8")
            config = {
                "providers": {
                    "claude": {
                        "delivery_mode": "claude_cli",
                        "runtime": {
                            "cli": "claude",
                            "env": {"CLAUDE_CONFIG_DIR": str(claude_config_dir)},
                        },
                    },
                    "claude2": {
                        "delivery_mode": "claude_cli",
                        "runtime": {
                            "cli": "claude",
                            "home": str(claude2_config_dir),
                            "env": {"CLAUDE_CONFIG_DIR": str(claude2_config_dir)},
                        },
                    },
                }
            }
            logged_in = subprocess.CompletedProcess(
                ["claude", "auth", "status"],
                0,
                '{"loggedIn":true}',
                "",
            )
            probe_envs: list[dict[str, str]] = []

            def fake_auth_status(
                _command: list[str],
                **kwargs: object,
            ) -> subprocess.CompletedProcess[str]:
                probe_envs.append(dict(kwargs["env"]))  # type: ignore[arg-type]
                return logged_in

            with (
                mock.patch.dict(os.environ, {}, clear=True),
                mock.patch.object(provider_permissions, "command_exists", return_value="/usr/bin/claude"),
                mock.patch.object(provider_permissions, "run_command", side_effect=fake_auth_status),
                mock.patch.object(common, "run_command", side_effect=fake_auth_status),
            ):
                claude2_probe = provider_permissions.probe_provider_auth(config, "claude2", force=True)
                claude_probe = provider_permissions.probe_provider_auth(config, "claude", force=True)

        self.assertTrue(claude2_probe["ready"])
        self.assertEqual(
            claude2_probe["metadata"]["credentials"],
            str(claude2_config_dir / ".credentials.json"),
        )
        self.assertEqual(claude2_probe["metadata"]["claude_config_dir"], str(claude2_config_dir))
        self.assertTrue(claude_probe["ready"])
        self.assertEqual(
            claude_probe["metadata"]["credentials"],
            str(claude_config_dir / ".credentials.json"),
        )
        self.assertEqual(claude_probe["metadata"]["claude_config_dir"], str(claude_config_dir))
        self.assertEqual(
            [env["CLAUDE_CONFIG_DIR"] for env in probe_envs],
            [
                str(claude2_config_dir),
                str(claude_config_dir),
            ],
        )

    def test_claude_probe_reuses_status_payload_for_refresh_lock_resolution(self) -> None:
        payload = {"loggedIn": True, "organization": {"orgId": "unit-shared-org"}}
        config = {"providers": {"claude2": {"account": "claude2"}}}
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            mock.patch.object(
                provider_permissions,
                "_claude_auth_status_payload",
                return_value=payload,
            ),
            mock.patch.object(provider_permissions, "claude_auth_ready", return_value=True) as auth_ready,
        ):
            probe = provider_permissions._claude_auth_probe(
                config, "claude2", "claude", {"HOME": tmpdir}
            )

        self.assertTrue(probe["ready"])
        self.assertEqual(auth_ready.call_args.kwargs["account_lock_key"], "claude2")
        self.assertIs(auth_ready.call_args.kwargs["auth_status_payload"], payload)

    def test_provider_capabilities_include_custom_gemini_provider(self) -> None:
        config = {
            "paths": {
                "status_file": ".orchestrator/ai-status.json",
                "activity_log": "ai-activity-log.jsonl",
                "current_work": "current-work.md",
                "dashboard": "dashboard-bundle.json",
                "claude_mcp_config": ".orchestrator/claude-approval-broker.mcp.json",
            },
            "agents": {},
            "providers": {
                "gemini": {
                    "delivery_mode": "gemini",
                    "gemini": {"cli": "gemini"},
                },
                "gemini2": {
                    "delivery_mode": "gemini",
                    "gemini": {
                        "cli": "gemini",
                        "config_home": "~/.gemini2",
                        "model": "gemini-2.5-flash-lite",
                        "env": {"GOOGLE_CLOUD_PROJECT": "gemini2-project"},
                    },
                },
                "claude": {},
                "codex": {},
                "copilot": {},
            },
        }

        def fake_find_extension(prefix: str) -> tuple[Path | None, str | None]:
            if prefix == "google.geminicodeassist":
                return Path("/tmp/google.geminicodeassist-2.79.0"), "2.79.0"
            return None, None

        with (
            mock.patch.object(provider_permissions, "_code_cli_info", return_value={}),
            mock.patch.object(provider_permissions, "_workspace_settings", return_value={"geminicodeassist.agentYoloMode": False}),
            mock.patch.object(provider_permissions, "_find_extension", side_effect=fake_find_extension),
            mock.patch.object(provider_permissions, "_claude_local_settings", return_value={"permissions": {}}),
            mock.patch.object(
                provider_permissions,
                "_gemini_settings",
                return_value={
                    "general": {"defaultApprovalMode": "auto_edit"},
                    "security": {
                        "enablePermanentToolApproval": True,
                        "autoAddToPolicyByDefault": True,
                        "disableYoloMode": False,
                        "auth": {"selectedType": "oauth-personal"},
                    },
                },
            ),
            mock.patch.object(provider_permissions, "_gemini_auth_ready", return_value=True),
            mock.patch.object(provider_permissions, "_gemini_selected_auth_type", return_value="oauth-personal"),
            mock.patch.object(provider_permissions, "_custom_agents_info", return_value={}),
            mock.patch.object(provider_permissions, "_relevant_extensions", return_value=[]),
            mock.patch.object(
                provider_permissions,
                "desired_workspace_settings",
                return_value={
                    "claudeCode.initialPermissionMode": "acceptEdits",
                    "claudeCode.allowDangerouslySkipPermissions": False,
                    "geminicodeassist.agentYoloMode": False,
                    "github.copilot.chat.backgroundAgent.enabled": False,
                    "github.copilot.chat.cloudAgent.enabled": False,
                    "github.copilot.chat.claudeAgent.enabled": False,
                },
            ),
            mock.patch.object(provider_permissions, "desired_claude_local_settings", return_value={"permissions": {"defaultMode": "acceptEdits"}}),
            mock.patch.object(
                provider_permissions,
                "desired_gemini_settings",
                return_value={
                    "general": {"defaultApprovalMode": "auto_edit"},
                    "security": {
                        "enablePermanentToolApproval": True,
                        "autoAddToPolicyByDefault": True,
                        "disableYoloMode": False,
                        "auth": {"selectedType": "oauth-personal"},
                    },
                },
            ),
            mock.patch.object(provider_permissions, "command_exists", side_effect=lambda cmd: "/usr/bin/gemini" if cmd == "gemini" else None),
            mock.patch.object(provider_permissions, "claude_auth_ready", return_value=False),
        ):
            report = provider_permissions.provider_capabilities(config)

        self.assertIn("gemini2", report["providers"])
        self.assertNotIn("qwen", report["providers"])
        self.assertTrue(report["providers"]["gemini2"]["auth_ready"])
        self.assertTrue(report["providers"]["gemini2"]["supports_auto_approve"])
        self.assertEqual(report["providers"]["gemini2"]["paths"]["binary"], "/usr/bin/gemini")
        self.assertEqual(report["providers"]["gemini2"]["paths"]["home"], os.path.expanduser("~/.gemini2"))
        self.assertEqual(report["providers"]["gemini2"]["selected_model"], "gemini-2.5-flash-lite")
        self.assertEqual(report["providers"]["gemini2"]["settings"]["gemini.model"], "gemini-2.5-flash-lite")
        self.assertEqual(report["providers"]["gemini2"]["settings"]["env.GOOGLE_CLOUD_PROJECT"], "gemini2-project")

    def test_claude_auth_probe_refreshes_oauth_when_needed(self) -> None:
        with mock.patch.object(provider_permissions, "claude_auth_ready", return_value=True) as claude_auth_ready:
            probe = provider_permissions._claude_auth_probe({}, "claude2", "/usr/bin/claude", {"HOME": "/tmp/claude2"})

        self.assertTrue(probe["ready"])
        self.assertEqual(probe["method"], "claude_auth_status_refresh")
        claude_auth_ready.assert_called_once()
        self.assertTrue(claude_auth_ready.call_args.kwargs["refresh_if_needed"])

    def test_claude_probe_preserves_shared_temporary_auth_result(self) -> None:
        retry = provider_permissions.ClaudeAuthRetry("Claude OAuth refresh temporarily unavailable (HTTP 429).", retry_after="120")
        with (
            mock.patch.object(provider_permissions, "_claude_auth_status_payload", return_value={}),
            mock.patch.object(provider_permissions, "claude_auth_ready", side_effect=retry),
        ):
            probe = provider_permissions._claude_auth_probe({}, "claude", "synthetic-cli", {})
        self.assertIs(probe["ready"], False)
        self.assertEqual(probe["status"], "auth_retry_after")
        self.assertEqual(probe["retry_at"], retry.retry_at)
        self.assertEqual(probe["source"], "live")
        self.assertEqual(probe["provider"], "claude")

    def test_claude_auth_probe_auth_only_does_not_invoke_cli_prompt(self) -> None:
        with (
            mock.patch.object(provider_permissions, "_claude_auth_status_payload", return_value={}),
            mock.patch.object(provider_permissions, "claude_auth_ready", return_value=True),
            mock.patch.object(provider_permissions, "run_command") as run_cmd,
        ):
            probe = provider_permissions._claude_auth_probe({}, "claude", "/usr/bin/claude", {}, check_capacity=False)
        self.assertTrue(probe["ready"])
        self.assertEqual(probe["method"], "claude_auth_status_refresh")
        self.assertEqual(probe["status"], "ready")
        run_cmd.assert_not_called()

    def test_claude_auth_probe_check_capacity_invokes_cli_prompt_and_detects_quota(self) -> None:
        quota_output = (
            'Claude runs at 04:15 and 06:37 UTC returned a rejected seven_day rate_limit_event '
            'and "You\'ve hit your weekly limit" with reset 2026-09-21 12:00 UTC.'
        )
        completed = subprocess.CompletedProcess(args=["/usr/bin/claude"], returncode=1, stdout="", stderr=quota_output)
        with (
            mock.patch.object(provider_permissions, "_claude_auth_status_payload", return_value={}),
            mock.patch.object(provider_permissions, "claude_auth_ready", return_value=True),
            mock.patch.object(provider_permissions, "run_command", return_value=completed) as run_cmd,
        ):
            probe = provider_permissions._claude_auth_probe({}, "claude", "/usr/bin/claude", {}, check_capacity=True)
        self.assertFalse(probe["ready"])
        self.assertEqual(probe["method"], "claude_prompt")
        self.assertEqual(probe["status"], "quota_reached")
        self.assertEqual(probe["quota_reset_at"], "2026-09-21T12:00:00Z")
        run_cmd.assert_called_once()
        self.assertIn("-p", run_cmd.call_args.args[0])

    def test_claude_auth_probe_check_capacity_succeeds(self) -> None:
        completed = subprocess.CompletedProcess(args=["/usr/bin/claude"], returncode=0, stdout="OK\n", stderr="")
        with (
            mock.patch.object(provider_permissions, "_claude_auth_status_payload", return_value={}),
            mock.patch.object(provider_permissions, "claude_auth_ready", return_value=True),
            mock.patch.object(provider_permissions, "run_command", return_value=completed) as run_cmd,
        ):
            probe = provider_permissions._claude_auth_probe({}, "claude", "/usr/bin/claude", {}, check_capacity=True)
        self.assertTrue(probe["ready"])
        self.assertEqual(probe["method"], "claude_prompt")
        self.assertEqual(probe["status"], "ready")
        run_cmd.assert_called_once()

    def _capacity_probe(self, events, *, code=1, stderr="", legacy=""):
        def run(command, **kwargs):
            output = legacy
            if command[command.index("--output-format") + 1] == "stream-json":
                output = "\n".join(json.dumps(event) for event in events)
            return subprocess.CompletedProcess(command, code, output, stderr)

        with (
            mock.patch.object(provider_permissions, "_claude_auth_status_payload", return_value={}),
            mock.patch.object(provider_permissions, "claude_auth_ready", return_value=True),
            mock.patch.object(provider_permissions, "run_command", side_effect=run) as prompt,
        ):
            probe = provider_permissions._claude_auth_probe(
                {}, "claude", "synthetic-cli", {"HOME": "/synthetic"}, check_capacity=True,
            )
        prompt.assert_called_once()
        command = prompt.call_args.args[0]
        self.assertEqual(command.count("-p"), 1)
        self.assertIn("--no-session-persistence", command)
        self.assertIn("stream-json", command)
        self.assertIn("--verbose", command)
        self.assertIn("--strict-mcp-config", command)
        self.assertEqual(command[command.index("--tools") + 1], "")
        self.assertNotIn("private-marker", json.dumps(probe))
        return probe

    def test_capacity_rejection_survives_generic_result_and_apply_probe(self):
        observed = datetime(2026, 12, 12, 18, 15, 26, tzinfo=timezone.utc)
        legacy = "You've hit your weekly limit · resets Dec 14, 12pm (UTC)"
        self.assertIsNone(provider_permissions.parse_quota_reset_at(legacy))
        for window, epoch, expected in (
            ("seven_day", 1797249600, "2026-12-14T12:00:00Z"),
            ("five_hour", 1797106200, "2026-12-12T20:10:00Z"),
        ):
            with self.subTest(window=window):
                probe = self._capacity_probe([
                    {"type": "rate_limit_event", "rate_limit_info": {
                        "status": "allowed_warning", "resetsAt": 1797100000}},
                    {"type": "rate_limit_event", "rate_limit_info": {
                        "status": "rejected", "rateLimitType": window,
                        "window": {"status": "allowed", "resetsAt": 1797200000},
                        "resetsAt": epoch}},
                    {"type": "result", "is_error": True, "result": "private-marker"},
                ], legacy=legacy)
                self.assertFalse(probe["ready"])
                self.assertEqual(probe["status"], "quota_reached")
                health = provider_health.apply_probe(
                    {}, endpoint_id="claude", account_id="shared", probe=probe, observed_at=observed,
                )
                account = health["accounts"]["shared"]
                self.assertEqual(account["retry_at"], expected)
                self.assertEqual(account["quota_reset_at"], expected)
                self.assertEqual(account["reason_kind"], "quota_terminal")
                self.assertEqual(health["endpoints"]["claude"]["state"], "healthy")

    def test_capacity_warning_and_nested_rejection_do_not_override_final_answer(self):
        nested = {"type": "rate_limit_event", "rate_limit_info": {
            "status": "rejected", "rateLimitType": "seven_day", "resetsAt": 1797249600,
        }}
        noise = [
            {"type": "assistant", "message": nested, "text": "OK"},
            {"type": "system", "init": "private-marker"},
            {"type": "rate_limit_event", "rate_limit_info": {
                "status": "allowed_warning", "rateLimitType": "seven_day",
                "overageStatus": "rejected", "resetsAt": 1797249600}},
            {"type": "rate_limit_event", "rate_limit_info": {"status": "unknown"}},
        ]
        success = {"type": "result", "subtype": "success", "is_error": False, "result": "OK"}
        probe = self._capacity_probe(noise + [success], code=0)
        self.assertTrue(probe["ready"])
        self.assertNotIn("quota_reset_at", probe)
        for tail, code in (
            ([], 0), ([success], 1), ([{**success, "is_error": True}], 0),
            ([{**success, "subtype": "error_max_turns"}], 0),
            ([{**success, "result": "OK\nprivate-marker"}], 0),
            ([success, {"type": "result", "result": "private-marker"}], 0),
            ([{"type": "result", "result": {"text": "OK"}}], 0),
        ):
            with self.subTest(tail=tail, code=code):
                probe = self._capacity_probe(noise + tail, code=code, stderr="OK")
                self.assertFalse(probe["ready"])
                self.assertNotEqual(probe["status"], "quota_reached")
                self.assertNotIn("quota_reset_at", probe)
        auth = self._capacity_probe(noise + [{"type": "result", "is_error": True,
                                              "api_error_status": 401, "result": "private-marker"}])
        self.assertEqual(auth["status"], "auth_failed")

    def test_capacity_rejection_without_valid_epoch_uses_only_text_or_default_retry(self):
        observed = datetime(2026, 12, 12, 18, 15, 26, tzinfo=timezone.utc)
        for epoch in (None, True, -1, 1797249600.5, 1797249600000, "invalid", {"resetsAt": 1797249600}):
            with self.subTest(epoch=epoch):
                info = {"status": "rejected", "nested": {"resetsAt": 1797249600}}
                if epoch is not None:
                    info["resetsAt"] = epoch
                probe = self._capacity_probe([
                    {"type": "rate_limit_event", "rate_limit_info": info},
                    {"type": "result", "result": "OK", "other": {"resetsAt": 1797249600}},
                ], code=0)
                self.assertFalse(probe["ready"])
                self.assertEqual(probe["status"], "quota_reached")
                self.assertNotIn("quota_reset_at", probe)
                health = provider_health.apply_probe(
                    {}, endpoint_id="claude", account_id="shared", probe=probe, observed_at=observed,
                )
                self.assertEqual(health["accounts"]["shared"]["retry_at"], "2026-12-12T18:16:26Z")
        text = self._capacity_probe([
            {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "resetsAt": 1797249600}},
            {"type": "result", "is_error": True, "result": "Hit your limit. Reset 2026-12-12 20:10 UTC"},
        ])
        self.assertEqual(text["quota_reset_at"], "2026-12-12T20:10:00Z")

    def test_claude_probe_ready_classifications(self) -> None:
        # 1. Quota reached
        ready, err, status = provider_permissions._claude_probe_ready(1, "", "hit your weekly limit")
        self.assertFalse(ready)
        self.assertEqual(status, "quota_reached")

        # 2. Auth failed
        ready, err, status = provider_permissions._claude_probe_ready(1, "", "401 Unauthorized")
        self.assertFalse(ready)
        self.assertEqual(status, "auth_failed")

        # 3. Empty output
        ready, err, status = provider_permissions._claude_probe_ready(0, "", "")
        self.assertFalse(ready)
        self.assertEqual(status, "empty_output")

        # 4. Unexpected output
        ready, err, status = provider_permissions._claude_probe_ready(0, "NOT_OK\n", "")
        self.assertFalse(ready)
        self.assertEqual(status, "unexpected_output")

        # 5. Ready
        ready, err, status = provider_permissions._claude_probe_ready(0, "OK\n", "")
        self.assertTrue(ready)
        self.assertIsNone(err)
        self.assertEqual(status, "ready")

    def test_parse_quota_reset_at_formats(self) -> None:
        self.assertEqual(
            provider_permissions.parse_quota_reset_at("reset 2026-09-21 12:00 UTC"),
            "2026-09-21T12:00:00Z",
        )
        self.assertEqual(
            provider_permissions.parse_quota_reset_at("reset 2026-09-21 12:00 +08:00"),
            "2026-09-21T04:00:00Z",
        )
        self.assertEqual(
            provider_permissions.parse_quota_reset_at("reset 2026-09-21T12:00+08:00"),
            "2026-09-21T04:00:00Z",
        )
        self.assertEqual(
            provider_permissions.parse_quota_reset_at("reset 2026-09-21 12:00 -05:00"),
            "2026-09-21T17:00:00Z",
        )
        self.assertEqual(
            provider_permissions.parse_quota_reset_at("reset 2026-09-21T12:00-05:00"),
            "2026-09-21T17:00:00Z",
        )
        self.assertEqual(
            provider_permissions.parse_quota_reset_at("try again at 2026-09-22 08:30:00 UTC"),
            "2026-09-22T08:30:00Z",
        )
        self.assertEqual(
            provider_permissions.parse_quota_reset_at('resets_at: 1789999999'),
            datetime.fromtimestamp(1789999999, tz=timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        )

    def test_targeted_pre_dispatch_probe_forces_selected_provider(self) -> None:
        config = {
            "providers": {
                "claude2": {
                    "delivery_mode": "claude_cli",
                    "runtime": {"cli": "claude"},
                }
            }
        }
        expected = {"provider": "claude2", "ready": False, "status": "auth_not_ready"}
        with (
            mock.patch.object(provider_permissions, "command_exists", return_value="/usr/bin/claude"),
            mock.patch.object(provider_permissions, "_claude_auth_probe", return_value=expected) as probe,
        ):
            result = provider_permissions.probe_provider_auth(config, "claude2", force=True)

        self.assertEqual(result, expected)
        probe.assert_called_once()
        self.assertTrue(probe.call_args.kwargs["force"])

    def test_codex_auth_probe_runs_exec_with_provider_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir) / "codex2"
            home.mkdir()
            (home / "auth.json").write_text(
                '{"tokens":{"access_token":"redacted","refresh_token":"redacted"}}',
                encoding="utf-8",
            )
            config = {
                "providers": {
                    "codex2": {
                        "codex": {
                            "codex_home": str(home),
                            "api_key_env": "OPENAI_API_KEY_CODEX2",
                            "model": "gpt-6-astra",
                            "model_reasoning_effort": "high",
                        }
                    }
                }
            }
            completed = subprocess.CompletedProcess(["codex"], 0, "OK\n", "")
            with (
                mock.patch.dict(os.environ, {"CODEX_SESSION_ID": "parent-session"}, clear=False),
                mock.patch.object(provider_permissions, "run_command", return_value=completed) as run_command,
            ):
                probe = provider_permissions._codex_auth_probe(config, "codex2", "/usr/bin/codex")

        self.assertTrue(probe["ready"])
        self.assertEqual(probe["method"], "codex_exec_oauth")
        command = run_command.call_args.args[0]
        self.assertEqual(command[:2], ["/usr/bin/codex", "exec"])
        self.assertIn("--skip-git-repo-check", command)
        self.assertIn("--ephemeral", command)
        self.assertEqual(command[command.index("--model") + 1], "gpt-6-astra")
        self.assertIn('model_reasoning_effort="high"', command)
        self.assertIn('approval_policy="never"', command)
        self.assertFalse([arg for arg in command if arg.startswith("ask_for_approval")])
        self.assertEqual(command[command.index("-s") + 1], "read-only")
        env = run_command.call_args.kwargs["env"]
        self.assertEqual(env["CODEX_HOME"], str(home))
        self.assertNotIn("CODEX_SESSION_ID", env)

    def test_codex_auth_probe_prunes_stale_sessions_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir) / "codex"
            day_dir = home / "sessions" / "2026" / "11" / "20"
            day_dir.mkdir(parents=True)
            (home / "auth.json").write_text('{"tokens":{"access_token":"ok"}}', encoding="utf-8")
            stale_file = day_dir / "rollout-old.jsonl"
            fresh_file = home / "sessions" / "rollout-fresh.jsonl"
            stale_file.write_text("{}", encoding="utf-8")
            fresh_file.write_text("{}", encoding="utf-8")
            old_ts = 1_700_000_000.0
            os.utime(stale_file, (old_ts, old_ts))
            config = {"providers": {"codex": {"codex": {"codex_home": str(home)}}}}
            completed = subprocess.CompletedProcess(["codex"], 0, "OK\n", "")
            with mock.patch.object(provider_permissions, "run_command", return_value=completed):
                probe = provider_permissions._codex_auth_probe(config, "codex", "/usr/bin/codex")
            self.assertTrue(probe["ready"])
            self.assertFalse(stale_file.exists())
            self.assertFalse(day_dir.exists())
            self.assertTrue(fresh_file.exists())

    def test_codex_auth_probe_honors_configured_api_key_env_without_emitting_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir) / "codex2"
            home.mkdir()
            config = {
                "providers": {
                    "codex2": {
                        "codex": {
                            "codex_home": str(home),
                            "api_key_env": "CODEX2_TEST_API_KEY",
                        }
                    }
                }
            }
            completed = subprocess.CompletedProcess(["codex"], 0, "OK\n", "")
            with (
                mock.patch.dict(os.environ, {"CODEX2_TEST_API_KEY": "test-secret"}, clear=True),
                mock.patch.object(provider_permissions, "run_command", return_value=completed) as run_command,
            ):
                probe = provider_permissions._codex_auth_probe(
                    config,
                    "codex2",
                    "/usr/bin/codex",
                    force=True,
                )

        self.assertTrue(probe["ready"])
        self.assertEqual(probe["method"], "codex_exec_api_key")
        self.assertEqual(run_command.call_args.kwargs["env"]["OPENAI_API_KEY"], "test-secret")
        serialized_metadata = json.dumps(probe["metadata"], sort_keys=True)
        self.assertNotIn("CODEX2_TEST_API_KEY", serialized_metadata)
        self.assertNotIn("test-secret", serialized_metadata)

    def test_codex_auth_probe_does_not_substitute_unconfigured_openai_api_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir) / "codex2"
            home.mkdir()
            config = {
                "providers": {
                    "codex2": {
                        "codex": {
                            "codex_home": str(home),
                            "api_key_env": "CODEX2_TEST_API_KEY",
                        }
                    }
                }
            }
            with (
                mock.patch.dict(os.environ, {"OPENAI_API_KEY": "unrelated-secret"}, clear=True),
                mock.patch.object(provider_permissions, "run_command") as run_command,
            ):
                probe = provider_permissions._codex_auth_probe(
                    config,
                    "codex2",
                    "/usr/bin/codex",
                    force=True,
                )

        self.assertFalse(probe["ready"])
        self.assertEqual(probe["status"], "auth_material_missing")
        self.assertFalse(probe["metadata"]["api_key_env_present"])
        self.assertNotIn("CODEX2_TEST_API_KEY", json.dumps(probe["metadata"], sort_keys=True))
        run_command.assert_not_called()

    def test_codex_probe_rejects_revoked_refresh_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir) / "codex2"
            home.mkdir()
            (home / "auth.json").write_text('{"tokens":{"access_token":"redacted","refresh_token":"redacted"}}', encoding="utf-8")
            config = {"providers": {"codex2": {"codex": {"codex_home": str(home)}}}}
            revoked = subprocess.CompletedProcess(
                ["codex"],
                1,
                "",
                "error refreshing token: refresh-token-revoked",
            )
            with (
                mock.patch.object(provider_permissions, "run_command", side_effect=[revoked, revoked]),
            ):
                probe = provider_permissions._codex_auth_probe(
                    config,
                    "codex2",
                    "/usr/bin/codex",
                    force=True,
                )

        self.assertFalse(probe["ready"])
        self.assertEqual(probe["status"], "refresh_token_revoked")

    def test_codex_probe_ready_rejects_login_status_output(self) -> None:
        ready, error, status = provider_permissions._codex_probe_ready(
            0,
            "Logged in as codex@example.test",
            "",
        )

        self.assertFalse(ready)
        self.assertEqual(status, "unexpected_output")
        self.assertIsNotNone(error)

    @staticmethod
    def _codex_cache_failure() -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            ["codex"],
            1,
            "",
            (
                "failed to load models_cache.json: missing field "
                "`supports_reasoning_summaries` at line 1 column 42"
            ),
        )

    @staticmethod
    def _codex_cache_config(home: Path) -> dict[str, object]:
        return {
            "providers": {
                "codex": {
                    "delivery_mode": "codex",
                    "account": "codex",
                    "codex": {"codex_home": str(home)},
                }
            }
        }

    def test_codex_compatible_models_cache_is_never_quarantined(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir) / "codex"
            home.mkdir()
            (home / "auth.json").write_text("{}", encoding="utf-8")
            cache = home / "models_cache.json"
            cache.write_text('{"compatible":true}', encoding="utf-8")
            config = self._codex_cache_config(home)
            completed = subprocess.CompletedProcess(["codex"], 0, "OK\n", "")
            with mock.patch.object(provider_permissions, "run_command", return_value=completed) as run_command:
                probe = provider_permissions._codex_auth_probe(
                    config,
                    "codex",
                    "/usr/bin/codex",
                    force=True,
                    recover_incompatible_models_cache=True,
                )

            self.assertTrue(probe["ready"])
            self.assertNotIn("auth_file", probe["metadata"])
            self.assertNotIn("api_key_env", probe["metadata"])
            self.assertNotIn("has_access_token", probe["metadata"])
            self.assertNotIn("has_refresh_token", probe["metadata"])
            self.assertTrue(cache.exists())
            self.assertEqual(list(home.glob("models_cache.json.quarantine.*")), [])
            run_command.assert_called_once()

    def test_codex_exact_incompatible_cache_refresh_success_recovers_provider(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir) / "codex"
            home.mkdir()
            (home / "auth.json").write_text("{}", encoding="utf-8")
            (home / "models_cache.json").write_text("incompatible", encoding="utf-8")
            config = self._codex_cache_config(home)
            success = subprocess.CompletedProcess(["codex"], 0, "OK\n", "")
            with mock.patch.object(
                provider_permissions,
                "run_command",
                side_effect=[self._codex_cache_failure(), success],
            ) as run_command:
                probe = provider_permissions._codex_auth_probe(
                    config,
                    "codex",
                    "/usr/bin/codex",
                    force=True,
                    recover_incompatible_models_cache=True,
                )

            self.assertTrue(probe["ready"])
            self.assertEqual(probe["status"], "ready")
            self.assertEqual(probe["metadata"]["models_cache_recovery"]["outcome"], "quarantined")
            self.assertEqual(run_command.call_count, 2)

    def test_codex_exact_incompatible_cache_is_quarantined_then_quota_is_classified(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir) / "codex"
            home.mkdir()
            (home / "auth.json").write_text("{}", encoding="utf-8")
            cache = home / "models_cache.json"
            cache_bytes = b'{"models":[{"slug":"gpt-5"}]}'
            cache.write_bytes(cache_bytes)
            config = self._codex_cache_config(home)
            quota = subprocess.CompletedProcess(
                ["codex"],
                1,
                "",
                "2026-08-02T16:01:06Z ERROR: You've hit your usage limit. "
                "Visit https://chatgpt.com/codex/settings/usage to purchase more credits "
                "or try again at Aug 9th, 2026 5:10 AM.",
            )
            with (
                mock.patch.object(provider_permissions, "command_exists", return_value="/usr/bin/codex"),
                mock.patch.object(
                    provider_permissions,
                    "run_command",
                    side_effect=[self._codex_cache_failure(), quota],
                ) as run_command,
            ):
                probe = provider_permissions.probe_provider_auth(
                    config,
                    "codex",
                    force=True,
                    recover_incompatible_models_cache=True,
                )

            self.assertFalse(probe["ready"])
            self.assertEqual(probe["status"], "quota_reached")
            self.assertEqual(probe["quota_reset_at"], "2026-08-09T05:10:00Z")
            recovery = probe["metadata"]["models_cache_recovery"]
            self.assertEqual(recovery["outcome"], "quarantined")
            self.assertEqual(
                recovery["evidence"]["sha256"],
                provider_permissions.hashlib.sha256(cache_bytes).hexdigest(),
            )
            self.assertFalse(cache.exists())
            quarantine = Path(recovery["quarantine_path"])
            self.assertTrue(quarantine.exists())
            self.assertEqual(quarantine.read_bytes(), cache_bytes)
            self.assertEqual(run_command.call_count, 2)

    def test_codex_cache_recovery_fails_closed_for_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir) / "codex"
            home.mkdir()
            (home / "auth.json").write_text("{}", encoding="utf-8")
            outside = Path(tmpdir) / "outside-cache.json"
            outside.write_text("do-not-move", encoding="utf-8")
            (home / "models_cache.json").symlink_to(outside)
            config = self._codex_cache_config(home)
            with mock.patch.object(
                provider_permissions,
                "run_command",
                return_value=self._codex_cache_failure(),
            ) as run_command:
                probe = provider_permissions._codex_auth_probe(
                    config,
                    "codex",
                    "/usr/bin/codex",
                    force=True,
                    recover_incompatible_models_cache=True,
                )

            self.assertFalse(probe["ready"])
            self.assertEqual(probe["status"], "models_cache_recovery_failed")
            self.assertEqual(
                probe["metadata"]["models_cache_recovery"]["reason"],
                "cache_path_unsafe_or_unowned",
            )
            self.assertEqual(outside.read_text(encoding="utf-8"), "do-not-move")
            run_command.assert_called_once()

    def test_codex_cache_recovery_fails_closed_for_provider_home_ancestor_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            real_parent = Path(tmpdir) / "real-parent"
            real_home = real_parent / "codex"
            real_home.mkdir(parents=True)
            (real_home / "auth.json").write_text("{}", encoding="utf-8")
            cache = real_home / "models_cache.json"
            cache.write_text("incompatible", encoding="utf-8")
            linked_parent = Path(tmpdir) / "linked-parent"
            linked_parent.symlink_to(real_parent, target_is_directory=True)
            configured_home = linked_parent / "codex"
            config = self._codex_cache_config(configured_home)
            with mock.patch.object(
                provider_permissions,
                "run_command",
                return_value=self._codex_cache_failure(),
            ) as run_command:
                probe = provider_permissions._codex_auth_probe(
                    config,
                    "codex",
                    "/usr/bin/codex",
                    force=True,
                    recover_incompatible_models_cache=True,
                )

            self.assertFalse(probe["ready"])
            self.assertEqual(probe["status"], "models_cache_recovery_failed")
            self.assertEqual(
                probe["metadata"]["models_cache_recovery"]["reason"],
                "provider_home_unsafe",
            )
            self.assertTrue(cache.exists())
            self.assertEqual(list(real_home.glob("models_cache.json.quarantine.*")), [])
            run_command.assert_called_once()

    def test_codex_cache_recovery_fails_closed_for_unowned_provider_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir) / "codex"
            home.mkdir()
            (home / "auth.json").write_text("{}", encoding="utf-8")
            cache = home / "models_cache.json"
            cache.write_text("incompatible", encoding="utf-8")
            config = self._codex_cache_config(home)
            with (
                mock.patch.object(
                    provider_permissions,
                    "run_command",
                    return_value=self._codex_cache_failure(),
                ) as run_command,
                mock.patch.object(
                    provider_permissions.os,
                    "geteuid",
                    return_value=os.geteuid() + 1,
                ),
            ):
                probe = provider_permissions._codex_auth_probe(
                    config,
                    "codex",
                    "/usr/bin/codex",
                    force=True,
                    recover_incompatible_models_cache=True,
                )

            self.assertEqual(probe["status"], "models_cache_recovery_failed")
            self.assertEqual(
                probe["metadata"]["models_cache_recovery"]["reason"],
                "provider_home_unowned",
            )
            self.assertTrue(cache.exists())
            run_command.assert_called_once()

    def test_codex_cache_quarantine_failure_does_not_spend_refresh_probe(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir) / "codex"
            home.mkdir()
            (home / "auth.json").write_text("{}", encoding="utf-8")
            cache = home / "models_cache.json"
            cache.write_text("incompatible", encoding="utf-8")
            config = self._codex_cache_config(home)
            with (
                mock.patch.object(
                    provider_permissions,
                    "run_command",
                    return_value=self._codex_cache_failure(),
                ) as run_command,
                mock.patch.object(provider_permissions.os, "replace", side_effect=OSError("denied")),
            ):
                probe = provider_permissions._codex_auth_probe(
                    config,
                    "codex",
                    "/usr/bin/codex",
                    force=True,
                    recover_incompatible_models_cache=True,
                )

            self.assertEqual(probe["status"], "models_cache_recovery_failed")
            self.assertEqual(
                probe["metadata"]["models_cache_recovery"]["reason"],
                "cache_quarantine_failed",
            )
            self.assertTrue(cache.exists())
            run_command.assert_called_once()

    def test_concurrent_codex_cache_probes_quarantine_one_exact_inode(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir) / "codex"
            home.mkdir()
            (home / "auth.json").write_text("{}", encoding="utf-8")
            (home / "models_cache.json").write_text("incompatible", encoding="utf-8")
            config = self._codex_cache_config(home)
            initial_probe_barrier = provider_permissions.threading.Barrier(2)
            call_lock = provider_permissions.threading.Lock()
            call_count = 0

            def probe_result(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
                nonlocal call_count
                with call_lock:
                    call_count += 1
                    current = call_count
                if current <= 2:
                    initial_probe_barrier.wait(timeout=5)
                    return self._codex_cache_failure()
                return subprocess.CompletedProcess(["codex"], 0, "OK\n", "")

            with mock.patch.object(provider_permissions, "run_command", side_effect=probe_result):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    results = list(
                        pool.map(
                            lambda _index: provider_permissions._codex_auth_probe(
                                config,
                                "codex",
                                "/usr/bin/codex",
                                force=True,
                                recover_incompatible_models_cache=True,
                            ),
                            range(2),
                        )
                    )

            self.assertEqual(call_count, 3)
            self.assertEqual(sorted(result["status"] for result in results), ["models_cache_recovery_failed", "ready"])
            self.assertEqual(len(list(home.glob("models_cache.json.quarantine.*"))), 1)

    def test_codex_usage_limit_without_reset_is_quota_not_auth(self) -> None:
        ready, error, status = provider_permissions._codex_probe_ready(
            1,
            "",
            "ERROR: You've hit your usage limit.",
        )

        self.assertFalse(ready)
        self.assertEqual(status, "quota_reached")
        self.assertEqual(error, "Codex usage limit reached.")
        self.assertIsNone(provider_permissions._codex_quota_reset_at(error))

    def test_codex_usage_limit_observed_human_reset_ignores_unrelated_log_timestamp(self) -> None:
        reset_at = provider_permissions._codex_quota_reset_at(
            "2026-08-02T16:01:06Z ERROR: You've hit your usage limit. "
            "Visit https://chatgpt.com/codex/settings/usage to purchase more credits "
            "or try again at Aug 9th, 2026 5:10 AM.",
            now=datetime(2026, 8, 2, 16, 1, 6, tzinfo=timezone.utc),
        )

        self.assertEqual(reset_at, "2026-08-09T05:10:00Z")

    def test_codex_usage_limit_time_only_reset_uses_next_local_occurrence(self) -> None:
        reset_at = provider_permissions._codex_quota_reset_at(
            "ERROR: You've hit your usage limit; try again at 4:55 PM.",
            now=datetime(2026, 8, 2, 17, 0, 0, tzinfo=timezone.utc),
        )

        self.assertEqual(reset_at, "2026-08-03T16:55:00Z")

    def test_codex_usage_limit_probe_without_reset_omits_quota_reset_at(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir) / "codex"
            home.mkdir()
            (home / "auth.json").write_text("{}", encoding="utf-8")
            config = self._codex_cache_config(home)
            quota = subprocess.CompletedProcess(
                ["codex"],
                1,
                "",
                "ERROR: You've hit your usage limit.",
            )
            with mock.patch.object(provider_permissions, "run_command", return_value=quota):
                probe = provider_permissions._codex_auth_probe(
                    config,
                    "codex",
                    "/usr/bin/codex",
                    force=True,
                )

        self.assertFalse(probe["ready"])
        self.assertEqual(probe["status"], "quota_reached")
        self.assertNotIn("quota_reset_at", probe)

    def test_codex_generic_malformed_cache_failure_is_never_quarantined(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir) / "codex"
            home.mkdir()
            (home / "auth.json").write_text("{}", encoding="utf-8")
            cache = home / "models_cache.json"
            cache.write_text("malformed", encoding="utf-8")
            config = self._codex_cache_config(home)
            malformed = subprocess.CompletedProcess(
                ["codex"],
                1,
                "",
                "failed to load models_cache.json: expected value at line 1 column 1",
            )
            with mock.patch.object(
                provider_permissions,
                "run_command",
                return_value=malformed,
            ) as run_command:
                probe = provider_permissions._codex_auth_probe(
                    config,
                    "codex",
                    "/usr/bin/codex",
                    force=True,
                    recover_incompatible_models_cache=True,
                )

            self.assertFalse(probe["ready"])
            self.assertEqual(probe["status"], "exit_1")
            self.assertNotIn("models_cache_recovery", probe["metadata"])
            self.assertTrue(cache.exists())
            self.assertEqual(list(home.glob("models_cache.json.quarantine.*")), [])
            run_command.assert_called_once()

    def test_codex_probe_timeout_stays_fail_closed_without_cache_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir) / "codex"
            home.mkdir()
            (home / "auth.json").write_text("{}", encoding="utf-8")
            cache = home / "models_cache.json"
            cache.write_text("compatible", encoding="utf-8")
            config = self._codex_cache_config(home)
            with mock.patch.object(
                provider_permissions,
                "run_command",
                side_effect=subprocess.TimeoutExpired(["codex"], 45),
            ):
                probe = provider_permissions._codex_auth_probe(
                    config,
                    "codex",
                    "/usr/bin/codex",
                    force=True,
                    recover_incompatible_models_cache=True,
                )

            self.assertFalse(probe["ready"])
            self.assertEqual(probe["status"], "probe_timeout")
            self.assertTrue(cache.exists())
            self.assertEqual(list(home.glob("models_cache.json.quarantine.*")), [])

    def test_codex_probe_never_reads_auth_json_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir) / "codex"
            home.mkdir()
            (home / "auth.json").write_text('{"tokens":{"refresh_token":"secret"}}', encoding="utf-8")
            config = self._codex_cache_config(home)
            completed = subprocess.CompletedProcess(["codex"], 0, "OK\n", "")
            with (
                mock.patch.object(provider_permissions, "load_json", side_effect=AssertionError("auth read")),
                mock.patch.object(provider_permissions, "run_command", return_value=completed),
            ):
                probe = provider_permissions._codex_auth_probe(
                    config,
                    "codex",
                    "/usr/bin/codex",
                    force=True,
                )

            self.assertTrue(probe["ready"])

    def test_provider_capabilities_marks_codex_revoked_token_auth_down(self) -> None:
        config = {
            "paths": {
                "status_file": ".orchestrator/ai-status.json",
                "activity_log": "ai-activity-log.jsonl",
                "current_work": "current-work.md",
                "dashboard": "dashboard-bundle.json",
                "claude_mcp_config": ".orchestrator/claude-approval-broker.mcp.json",
            },
            "agents": {},
            "providers": {
                "codex": {"delivery_mode": "codex", "codex": {"cli": "codex"}},
                "codex2": {"delivery_mode": "codex", "codex": {"cli": "codex"}},
                "claude": {},
                "gemini": {},
                "copilot": {},
            },
        }

        def fake_codex_probe(config: dict, provider_id: str, binary: str | None, **kwargs: object) -> dict:
            # SUP-PROVIDER-POOL-PROBE-GATE-001: the periodic capability report is
            # telemetry, so it must NOT force a fresh `codex exec` smoke. The
            # forced probe belongs to probe_provider_auth at the launch gate.
            self.assertFalse(kwargs.get("force", False))
            return {
                "provider": provider_id,
                "kind": "codex",
                "ready": provider_id != "codex2",
                "method": "codex_exec_oauth",
                "status": "ready" if provider_id != "codex2" else "refresh_token_revoked",
                "error": None if provider_id != "codex2" else "refresh-token-revoked",
                "checked_at": "2026-06-14T15:00:00Z",
                "last_auth_probe_at": "2026-06-14T15:00:00Z",
                "source": "live",
            }

        with (
            mock.patch.object(provider_permissions, "_code_cli_info", return_value={}),
            mock.patch.object(provider_permissions, "_workspace_settings", return_value={}),
            mock.patch.object(provider_permissions, "_find_extension", return_value=(None, None)),
            mock.patch.object(provider_permissions, "_claude_local_settings", return_value={"permissions": {}}),
            mock.patch.object(provider_permissions, "_gemini_settings", return_value={}),
            mock.patch.object(provider_permissions, "_gemini_auth_ready", return_value=False),
            mock.patch.object(provider_permissions, "_custom_agents_info", return_value={}),
            mock.patch.object(provider_permissions, "_relevant_extensions", return_value=[]),
            mock.patch.object(
                provider_permissions,
                "desired_workspace_settings",
                return_value={
                    "claudeCode.initialPermissionMode": "acceptEdits",
                    "claudeCode.allowDangerouslySkipPermissions": False,
                    "geminicodeassist.agentYoloMode": False,
                    "github.copilot.chat.backgroundAgent.enabled": False,
                    "github.copilot.chat.cloudAgent.enabled": False,
                    "github.copilot.chat.claudeAgent.enabled": False,
                },
            ),
            mock.patch.object(
                provider_permissions,
                "desired_claude_local_settings",
                return_value={"permissions": {"defaultMode": "acceptEdits"}},
            ),
            mock.patch.object(
                provider_permissions,
                "desired_gemini_settings",
                return_value={
                    "general": {"defaultApprovalMode": "auto_edit"},
                    "security": {
                        "enablePermanentToolApproval": True,
                        "autoAddToPolicyByDefault": True,
                        "disableYoloMode": False,
                    },
                },
            ),
            mock.patch.object(
                provider_permissions,
                "command_exists",
                side_effect=lambda cmd: "/usr/bin/codex" if cmd == "codex" else None,
            ),
            mock.patch.object(provider_permissions, "claude_auth_ready", return_value=False),
            mock.patch.object(provider_permissions, "_codex_auth_probe", side_effect=fake_codex_probe),
        ):
            report = provider_permissions.provider_capabilities(config)

        self.assertFalse(report["providers"]["codex2"]["auth_ready"])
        self.assertFalse(report["providers"]["codex2"]["local_cli_worker_supported"])
        self.assertFalse(report["providers"]["codex2"]["supports_auto_approve"])

    def test_provider_capabilities_include_custom_antigravity_provider(self) -> None:
        config = {
            "paths": {
                "status_file": ".orchestrator/ai-status.json",
                "activity_log": "ai-activity-log.jsonl",
                "current_work": "current-work.md",
                "dashboard": "dashboard-bundle.json",
                "claude_mcp_config": ".orchestrator/claude-approval-broker.mcp.json",
            },
            "agents": {},
            "providers": {
                "antigravity": {
                    "delivery_mode": "antigravity",
                    "antigravity": {"cli": "agy"},
                },
                "antigravity2": {
                    "delivery_mode": "antigravity",
                    "antigravity": {
                        "cli": "agy",
                        "config_home": "~/.gemini-agy2",
                        "print_timeout": "15m",
                    },
                },
                "claude": {},
                "gemini": {},
                "codex": {},
                "copilot": {},
            },
        }

        def fake_antigravity_probe(config: dict, provider_id: str, binary: str | None) -> dict:
            return {
                "provider": provider_id,
                "kind": "antigravity",
                "ready": provider_id == "antigravity2",
                "method": "agy_prompt_oauth",
                "error": None if provider_id == "antigravity2" else "missing",
                "checked_at": "2026-06-06T12:00:00Z",
                "last_auth_probe_at": "2026-06-06T12:00:00Z",
            }

        with (
            mock.patch.object(provider_permissions, "_code_cli_info", return_value={}),
            mock.patch.object(provider_permissions, "_workspace_settings", return_value={}),
            mock.patch.object(provider_permissions, "_find_extension", return_value=(None, None)),
            mock.patch.object(provider_permissions, "_claude_local_settings", return_value={"permissions": {}}),
            mock.patch.object(provider_permissions, "_gemini_settings", return_value={}),
            mock.patch.object(provider_permissions, "_gemini_auth_ready", return_value=False),
            mock.patch.object(provider_permissions, "_custom_agents_info", return_value={}),
            mock.patch.object(provider_permissions, "_relevant_extensions", return_value=[]),
            mock.patch.object(
                provider_permissions,
                "desired_workspace_settings",
                return_value={
                    "claudeCode.initialPermissionMode": "acceptEdits",
                    "claudeCode.allowDangerouslySkipPermissions": False,
                    "geminicodeassist.agentYoloMode": False,
                    "github.copilot.chat.backgroundAgent.enabled": False,
                    "github.copilot.chat.cloudAgent.enabled": False,
                    "github.copilot.chat.claudeAgent.enabled": False,
                },
            ),
            mock.patch.object(provider_permissions, "desired_claude_local_settings", return_value={"permissions": {"defaultMode": "acceptEdits"}}),
            mock.patch.object(
                provider_permissions,
                "desired_gemini_settings",
                return_value={
                    "general": {"defaultApprovalMode": "auto_edit"},
                    "security": {
                        "enablePermanentToolApproval": True,
                        "autoAddToPolicyByDefault": True,
                        "disableYoloMode": False,
                    },
                },
            ),
            mock.patch.object(provider_permissions, "command_exists", side_effect=lambda cmd: "/usr/bin/agy" if cmd == "agy" else None),
            mock.patch.object(provider_permissions, "claude_auth_ready", return_value=False),
            mock.patch.object(provider_permissions, "_antigravity_auth_probe", side_effect=fake_antigravity_probe),
        ):
            report = provider_permissions.provider_capabilities(config)

        self.assertIn("antigravity2", report["providers"])
        self.assertTrue(report["providers"]["antigravity2"]["auth_ready"])
        self.assertTrue(report["providers"]["antigravity2"]["supports_auto_approve"])
        self.assertEqual(report["providers"]["antigravity2"]["paths"]["binary"], "/usr/bin/agy")
        self.assertEqual(report["providers"]["antigravity2"]["paths"]["home"], os.path.expanduser("~/.gemini-agy2"))
        self.assertEqual(report["providers"]["antigravity2"]["settings"]["antigravity.print_timeout"], "15m")

    def test_antigravity_probe_ready_requires_nonempty_output(self) -> None:
        # `agy --prompt` exits 0 with empty output when the OAuth token is
        # revoked, so a clean exit code alone must NOT be treated as ready.
        ready, error, status = provider_permissions._antigravity_probe_ready(0, "", "")
        self.assertFalse(ready)
        self.assertEqual(status, "empty_output")
        self.assertIsNotNone(error)

        ready, error, status = provider_permissions._antigravity_probe_ready(0, "OK", "OK")
        self.assertTrue(ready)
        self.assertIsNone(error)
        self.assertEqual(status, "ready")

        ready, _error, status = provider_permissions._antigravity_probe_ready(
            0, "", "error getting token source: You are not logged into Antigravity."
        )
        self.assertFalse(ready)
        self.assertEqual(status, "not_logged_in")

        ready, _error, status = provider_permissions._antigravity_probe_ready(1, "", "boom")
        self.assertFalse(ready)
        self.assertEqual(status, "exit_1")

        ready, _error, status = provider_permissions._antigravity_probe_ready(
            0, "", "Individual quota reached. Contact your administrator to enable overages."
        )
        self.assertFalse(ready)
        self.assertEqual(status, "quota_reached")

    def test_antigravity_probe_ready_trusts_model_output_over_trailing_native_marker(self) -> None:
        # Captured 2026-09-17: the CLI logged "authenticated successfully" and then,
        # 26 microseconds later, a userInfo cache refresh logged "not logged into
        # Antigravity" while the prompt round-trip still answered "OK".
        native_log = "\n".join(
            [
                "W0917 02:59:52.246833 cache.go:135] error getting token source: You are not logged into Antigravity.",
                "I0917 02:59:52.325494 server_oauth.go:201] OAuth: authenticated successfully as user@example.com",
                "W0917 02:59:52.325520 cache.go:135] Cache(userInfo): Singleflight refresh failed: You are not logged into Antigravity.",
                "E0917 02:59:52.325569 errorreport.go:224] error getting token source: You are not logged into Antigravity.",
            ]
        )
        ready, error, status = provider_permissions._antigravity_probe_ready(
            0, "OK", "OK", native_log=native_log
        )
        self.assertTrue(ready)
        self.assertIsNone(error)
        self.assertEqual(status, "ready")

        # The same native trail with no model output is still a silent failure.
        ready, _error, status = provider_permissions._antigravity_probe_ready(
            0, "", "", native_log=native_log
        )
        self.assertFalse(ready)
        self.assertEqual(status, "not_logged_in")

        # A marker in the process output itself fails closed even with output.
        notice = "You are not logged into Antigravity."
        ready, _error, status = provider_permissions._antigravity_probe_ready(
            0, notice, notice, native_log=""
        )
        self.assertFalse(ready)
        self.assertEqual(status, "not_logged_in")

    def test_antigravity_auth_probe_not_ready_on_silent_exit_zero(self) -> None:
        config = {
            "providers": {"antigravity": {"antigravity": {"cli": "agy"}}},
        }
        token = Path(os.path.expanduser("~/x-token"))
        silent = subprocess.CompletedProcess(args=["agy"], returncode=0, stdout="", stderr="")
        with (
            mock.patch.object(
                provider_permissions, "_antigravity_auth_metadata",
                return_value={"oauth_token_exists": True, "gemini_api_key_present": False, "oauth_token": str(token)},
            ),
            mock.patch.object(provider_permissions, "run_command", return_value=silent),
        ):
            record = provider_permissions._antigravity_auth_probe(config, "antigravity", "/usr/bin/agy")
        self.assertFalse(record["ready"])
        self.assertEqual(record["status"], "empty_output")

    def test_antigravity_auth_probe_uses_configured_available_model(self) -> None:
        config = {
            "providers": {
                "antigravity": {
                    "antigravity": {
                        "cli": "agy",
                        "model": "gemini-3.6-flash-low",
                    }
                }
            },
        }
        token = Path(os.path.expanduser("~/x-token"))
        success = subprocess.CompletedProcess(args=["agy"], returncode=0, stdout="OK\n", stderr="")
        with (
            mock.patch.object(
                provider_permissions, "_antigravity_auth_metadata",
                return_value={"oauth_token_exists": True, "gemini_api_key_present": False, "oauth_token": str(token)},
            ),
            mock.patch.object(provider_permissions, "run_command", return_value=success) as run_command,
        ):
            record = provider_permissions._antigravity_auth_probe(config, "antigravity", "/usr/bin/agy")

        self.assertTrue(record["ready"])
        command = run_command.call_args.args[0]
        self.assertEqual(command[command.index("--model") + 1], "gemini-3.6-flash-low")

    def test_antigravity_capacity_probe_reads_zero_token_usage_and_clears_stale_cooldown(self) -> None:
        import model_rotation

        with tempfile.TemporaryDirectory() as tmpdir:
            config = self._rotation_probe_config(tmpdir)
            model_rotation.cool_slot(config, "antigravity", model_rotation.SLOT_PRIMARY)
            usage = {
                "status": "SUCCESS",
                "command": {"data": {"groups": [
                    {"name": "Gemini Models", "buckets": [
                        {"window": "weekly", "remaining_fraction": 0.4, "reset_time": "2026-09-24T00:00:00Z"},
                        {"window": "5h", "remaining_fraction": 0.5},
                    ]},
                    {"name": "Claude and GPT models", "buckets": [
                        {"window": "weekly", "remaining_fraction": 0.2},
                        {"window": "5h", "remaining_fraction": 0.2},
                    ]},
                ]}},
            }
            response = subprocess.CompletedProcess(args=["agy"], returncode=0, stdout=json.dumps(usage), stderr="")
            run_command = mock.Mock(return_value=response)
            p1, p2 = self._probe_patches(run_command)
            with p1, p2:
                record = provider_permissions._antigravity_auth_probe(
                    config, "antigravity", "/usr/bin/agy", check_capacity=True
                )

            self.assertTrue(record["ready"])
            self.assertEqual(record["method"], "agy_usage")
            self.assertEqual(record["metadata"]["rotation_slot"], model_rotation.SLOT_PRIMARY)
            self.assertFalse(model_rotation.slot_cooling(config, "antigravity", model_rotation.SLOT_PRIMARY))
            command = run_command.call_args.args[0]
            self.assertEqual(command[command.index("--prompt") + 1], "/usage")
            self.assertNotIn("--model", command)

    def test_antigravity_capacity_probe_uses_usage_reset_horizon(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            config = self._rotation_probe_config(tmpdir)
            usage = {
                "status": "SUCCESS",
                "command": {"data": {"groups": [
                    {"name": "Gemini Models", "buckets": [
                        {"window": "weekly", "remaining_fraction": 0, "reset_time": "2026-09-23T02:29:52Z"},
                        {"window": "5h", "disabled": True, "remaining_fraction": 0.6},
                    ]},
                    {"name": "Claude and GPT models", "buckets": [
                        {"window": "weekly", "remaining_fraction": 0.2},
                        {"window": "5h", "remaining_fraction": 0, "reset_time": "2026-09-21T15:17:25Z"},
                    ]},
                ]}},
            }
            response = subprocess.CompletedProcess(args=["agy"], returncode=0, stdout=json.dumps(usage), stderr="")
            run_command = mock.Mock(return_value=response)
            p1, p2 = self._probe_patches(run_command)
            with p1, p2:
                record = provider_permissions._antigravity_auth_probe(
                    config, "antigravity", "/usr/bin/agy", check_capacity=True
                )

            self.assertFalse(record["ready"])
            self.assertEqual(record["status"], "quota_reached")
            self.assertEqual(record["quota_reset_at"], "2026-09-21T15:17:25Z")

    def test_antigravity_capacity_probe_rotates_to_the_available_usage_family(self) -> None:
        import model_rotation

        with tempfile.TemporaryDirectory() as tmpdir:
            config = self._rotation_probe_config(tmpdir)
            usage = {
                "status": "SUCCESS",
                "command": {"data": {"groups": [
                    {"name": "Gemini Models", "buckets": [
                        {"window": "weekly", "remaining_fraction": 0, "reset_time": "2026-09-23T02:29:52Z"},
                        {"window": "5h", "disabled": True, "remaining_fraction": 0.6},
                    ]},
                    {"name": "Claude and GPT models", "buckets": [
                        {"window": "weekly", "remaining_fraction": 0.2},
                        {"window": "5h", "remaining_fraction": 0.5},
                    ]},
                ]}},
            }
            response = subprocess.CompletedProcess(args=["agy"], returncode=0, stdout=json.dumps(usage), stderr="")
            run_command = mock.Mock(return_value=response)
            p1, p2 = self._probe_patches(run_command)
            with p1, p2:
                record = provider_permissions._antigravity_auth_probe(
                    config, "antigravity", "/usr/bin/agy", check_capacity=True
                )

            self.assertTrue(record["ready"])
            self.assertEqual(record["metadata"]["rotation_slot"], model_rotation.SLOT_FALLBACK)
            self.assertTrue(model_rotation.slot_cooling(config, "antigravity", model_rotation.SLOT_PRIMARY))

    def _rotation_probe_config(self, tmpdir: str) -> dict:
        return {
            "paths": {"state_file": str(Path(tmpdir) / "state.json")},
            "providers": {
                "antigravity": {
                    "account": "antigravity",
                    "antigravity": {"cli": "agy", "model": "gemini-3.6-flash-low"},
                    "model_rotation": {
                        "enabled": True,
                        "primary": "",
                        "fallback": "Claude Sonnet 4.6 (Thinking)",
                        "cooldown_seconds": 900,
                    },
                }
            },
        }

    def _probe_patches(self, run_command_mock):
        token = Path(os.path.expanduser("~/x-token"))
        return (
            mock.patch.object(
                provider_permissions, "_antigravity_auth_metadata",
                return_value={"oauth_token_exists": True, "gemini_api_key_present": False, "oauth_token": str(token)},
            ),
            mock.patch.object(provider_permissions, "run_command", run_command_mock),
        )

    def test_antigravity_auth_probe_quota_rotates_to_fallback_model(self) -> None:
        # Regression for 2026-07-27: a Gemini-quota probe failure marked the whole
        # account auth-down before dispatch (where rotation lives) could run, so
        # the lane deadlocked until the weekly reset even though the fallback
        # model still had quota.
        import model_rotation
        with tempfile.TemporaryDirectory() as tmpdir:
            config = self._rotation_probe_config(tmpdir)
            quota = subprocess.CompletedProcess(
                args=["agy"], returncode=1, stdout="",
                stderr="Error: Individual quota reached. Resets in 17h.",
            )
            ok = subprocess.CompletedProcess(args=["agy"], returncode=0, stdout="OK\n", stderr="")
            run_command = mock.Mock(side_effect=[quota, ok])
            p1, p2 = self._probe_patches(run_command)
            with p1, p2:
                record = provider_permissions._antigravity_auth_probe(config, "antigravity", "/usr/bin/agy")

            self.assertTrue(record["ready"])
            self.assertEqual(run_command.call_count, 2)
            first = run_command.call_args_list[0].args[0]
            second = run_command.call_args_list[1].args[0]
            self.assertEqual(first[first.index("--model") + 1], "gemini-3.6-flash-low")
            self.assertEqual(second[second.index("--model") + 1], "Claude Sonnet 4.6 (Thinking)")
            self.assertEqual(record["metadata"]["rotation_slot"], model_rotation.SLOT_FALLBACK)
            # The probed-out model is cooled so the dispatch adapter rotates too.
            self.assertTrue(
                model_rotation.slot_cooling(config, "antigravity", model_rotation.SLOT_PRIMARY)
            )

    def test_antigravity_auth_probe_probes_active_rotation_model(self) -> None:
        import model_rotation
        with tempfile.TemporaryDirectory() as tmpdir:
            config = self._rotation_probe_config(tmpdir)
            model_rotation.cool_slot(config, "antigravity", model_rotation.SLOT_PRIMARY)
            ok = subprocess.CompletedProcess(args=["agy"], returncode=0, stdout="OK\n", stderr="")
            run_command = mock.Mock(return_value=ok)
            p1, p2 = self._probe_patches(run_command)
            with p1, p2:
                record = provider_permissions._antigravity_auth_probe(config, "antigravity", "/usr/bin/agy")

            self.assertTrue(record["ready"])
            self.assertEqual(run_command.call_count, 1)
            command = run_command.call_args.args[0]
            self.assertEqual(command[command.index("--model") + 1], "Claude Sonnet 4.6 (Thinking)")

    def test_antigravity_auth_probe_quota_on_both_models_reports_down(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            config = self._rotation_probe_config(tmpdir)
            quota = subprocess.CompletedProcess(
                args=["agy"], returncode=1, stdout="",
                stderr="Error: Individual quota reached.",
            )
            run_command = mock.Mock(return_value=quota)
            p1, p2 = self._probe_patches(run_command)
            with p1, p2:
                record = provider_permissions._antigravity_auth_probe(config, "antigravity", "/usr/bin/agy")

            self.assertFalse(record["ready"])
            self.assertEqual(record["status"], "quota_reached")
            self.assertEqual(run_command.call_count, 2)

    def test_antigravity_auth_probe_skips_when_every_model_cools(self) -> None:
        # Observed 2026-07-28: with both slots cooling the probe fell back to the
        # primary, spent a call on a model already known exhausted, and its
        # quota_reached path re-cooled that slot -- shortening a longer running
        # cooldown (an 18:00Z entry was clobbered to 13:02Z).
        import model_rotation
        with tempfile.TemporaryDirectory() as tmpdir:
            config = self._rotation_probe_config(tmpdir)
            model_rotation.cool_slot(config, "antigravity", model_rotation.SLOT_PRIMARY, seconds=36000)
            model_rotation.cool_slot(config, "antigravity", model_rotation.SLOT_FALLBACK)
            before = json.loads(model_rotation.cooldown_file_path(config).read_text(encoding="utf-8"))

            run_command = mock.Mock(side_effect=AssertionError("must not probe while every model cools"))
            p1, p2 = self._probe_patches(run_command)
            with p1, p2:
                record = provider_permissions._antigravity_auth_probe(config, "antigravity", "/usr/bin/agy")

            self.assertFalse(record["ready"])
            self.assertEqual(record["status"], "rotation_models_cooling")
            self.assertEqual(run_command.call_count, 0)
            # The longer cooldown survives untouched.
            after = json.loads(model_rotation.cooldown_file_path(config).read_text(encoding="utf-8"))
            self.assertEqual(after, before)

    def test_antigravity_auth_probe_quota_without_rotation_stays_down(self) -> None:
        config = {
            "providers": {"antigravity": {"antigravity": {"cli": "agy", "model": "gemini-3.6-flash-low"}}},
        }
        quota = subprocess.CompletedProcess(
            args=["agy"], returncode=1, stdout="",
            stderr="Error: Individual quota reached.",
        )
        run_command = mock.Mock(return_value=quota)
        p1, p2 = self._probe_patches(run_command)
        with p1, p2:
            record = provider_permissions._antigravity_auth_probe(config, "antigravity", "/usr/bin/agy")

        self.assertFalse(record["ready"])
        self.assertEqual(run_command.call_count, 1)

    def test_antigravity_probe_binds_a_distinct_log_file_per_call(self) -> None:
        # Regression for OPS-AGY-PROVIDER-ERROR-OBSERVABILITY-001: each probe
        # invocation must bind its own native `--log-file` so a leftover file
        # from an earlier, unrelated probe can never be misread as evidence
        # for the current one (a "stale or mismatched" native log).
        config = {"providers": {"antigravity": {"antigravity": {"cli": "agy"}}}}
        ok = subprocess.CompletedProcess(args=["agy"], returncode=0, stdout="OK\n", stderr="")
        run_command = mock.Mock(return_value=ok)
        p1, p2 = self._probe_patches(run_command)
        with p1, p2:
            provider_permissions._antigravity_auth_probe(config, "antigravity", "/usr/bin/agy")
            provider_permissions._antigravity_auth_probe(config, "antigravity", "/usr/bin/agy")
        first_command = run_command.call_args_list[0].args[0]
        second_command = run_command.call_args_list[1].args[0]
        first_log = first_command[first_command.index("--log-file") + 1]
        second_log = second_command[second_command.index("--log-file") + 1]
        self.assertNotEqual(first_log, second_log)

    def test_antigravity_probe_timeout_does_not_read_a_native_log(self) -> None:
        # A timed-out probe process may not have produced any native log yet;
        # the timeout path must not attempt to read one, and must not raise.
        config = {"providers": {"antigravity": {"antigravity": {"cli": "agy"}}}}
        run_command = mock.Mock(side_effect=subprocess.TimeoutExpired(cmd=["agy"], timeout=45))
        p1, p2 = self._probe_patches(run_command)
        with p1, p2:
            record = provider_permissions._antigravity_auth_probe(config, "antigravity", "/usr/bin/agy")
        self.assertFalse(record["ready"])
        self.assertEqual(record["status"], "probe_timeout")

    def test_antigravity_auth_probe_rotates_using_native_log_only_quota_evidence(self) -> None:
        # The primary model's quota failure can also surface only in the
        # native CLI log with empty stdout/stderr; rotation to the fallback
        # model must still occur from that evidence alone.
        import model_rotation

        with tempfile.TemporaryDirectory() as tmpdir:
            config = self._rotation_probe_config(tmpdir)
            silent = subprocess.CompletedProcess(args=["agy"], returncode=0, stdout="", stderr="")
            ok = subprocess.CompletedProcess(args=["agy"], returncode=0, stdout="OK\n", stderr="")

            def fake_run_command(command, **kwargs):
                if fake_run_command.calls == 0:
                    log_path = Path(command[command.index("--log-file") + 1])
                    log_path.parent.mkdir(parents=True, exist_ok=True)
                    log_path.write_text(
                        "code=429 RESOURCE_EXHAUSTED Individual quota reached\n", encoding="utf-8"
                    )
                    fake_run_command.calls += 1
                    return silent
                fake_run_command.calls += 1
                return ok

            fake_run_command.calls = 0
            run_command = mock.Mock(side_effect=fake_run_command)
            p1, p2 = self._probe_patches(run_command)
            with p1, p2:
                record = provider_permissions._antigravity_auth_probe(config, "antigravity", "/usr/bin/agy")

            self.assertTrue(record["ready"])
            self.assertEqual(run_command.call_count, 2)
            self.assertEqual(record["metadata"]["rotation_slot"], model_rotation.SLOT_FALLBACK)
            self.assertTrue(
                model_rotation.slot_cooling(config, "antigravity", model_rotation.SLOT_PRIMARY)
            )

class ProviderProbeGateTest(unittest.TestCase):
    """Exact endpoint probes never inherit capability-report health cache."""

    @staticmethod
    def _codex_config(codex_home: Path, capabilities: Path) -> dict:
        return {
            "paths": {"provider_capabilities": str(capabilities)},
            "provider_auth": {"probe_interval_seconds": 900},
            "providers": {
                "codex": {
                    "delivery_mode": "codex",
                    "codex": {"cli": "codex", "codex_home": str(codex_home)},
                }
            },
        }

    def test_codex_probe_is_live_even_when_capability_report_has_recent_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            codex_home = root / "codex-home"
            codex_home.mkdir()
            (codex_home / "auth.json").write_text(
                '{"tokens":{"access_token":"redacted","refresh_token":"redacted"}}',
                encoding="utf-8",
            )
            capabilities = root / "provider-capabilities.json"
            capabilities.write_text(
                json.dumps({"providers": {"codex": {"auth_ready": True}}}),
                encoding="utf-8",
            )
            config = self._codex_config(codex_home, capabilities)
            completed = subprocess.CompletedProcess(["codex"], 0, "OK\n", "")

            with mock.patch.object(
                provider_permissions, "run_command", return_value=completed
            ) as run_command:
                probe = provider_permissions._codex_auth_probe(
                    config, "codex", "/usr/bin/codex", force=False
                )

        run_command.assert_called_once()
        self.assertTrue(probe["ready"])
        self.assertEqual(probe["source"], "live")

    def test_targeted_probe_provider_auth_force_still_runs_a_fresh_probe(self) -> None:
        """The launch gate must never inherit the telemetry cache."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            codex_home = root / "codex-home"
            codex_home.mkdir()
            (codex_home / "auth.json").write_text(
                '{"tokens":{"access_token":"redacted","refresh_token":"redacted"}}',
                encoding="utf-8",
            )
            capabilities = root / "provider-capabilities.json"
            capabilities.write_text(
                json.dumps({"providers": {"codex": {"auth_ready": True}}}),
                encoding="utf-8",
            )
            config = self._codex_config(codex_home, capabilities)

            completed = subprocess.CompletedProcess(["codex"], 0, "OK\n", "")
            with (
                mock.patch.object(
                    provider_permissions, "command_exists", side_effect=lambda cmd: f"/usr/bin/{cmd}"
                ),
                mock.patch.object(
                    provider_permissions, "run_command", return_value=completed
                ) as run_command,
            ):
                probe = provider_permissions.probe_provider_auth(config, "codex", force=True)

        run_command.assert_called_once()
        self.assertEqual(run_command.call_args.args[0][:2], ["/usr/bin/codex", "exec"])
        self.assertEqual(probe["source"], "live")
        self.assertTrue(probe["ready"])

    def test_codex_auth_probe_closes_stdin_so_cli_blocking_on_inherited_stdin_succeeds(self) -> None:
        """Prove that inherited stdin is closed with DEVNULL so CLI reading stdin succeeds and becomes healthy,
        while inherited open stdin reproduces timeout."""
        from rewrite import provider_health

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            codex_home = root / "codex-home"
            codex_home.mkdir()
            (codex_home / "auth.json").write_text(
                '{"tokens":{"access_token":"redacted","refresh_token":"redacted"}}',
                encoding="utf-8",
            )
            fake_cli = root / "fake_codex.py"
            fake_cli.write_text(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "# Read from stdin; if stdin is DEVNULL, EOF is returned immediately.\n"
                "# If stdin is an unclosed inherited pipe, read() blocks until timeout.\n"
                "sys.stdin.read()\n"
                "print('OK')\n",
                encoding="utf-8",
            )
            fake_cli.chmod(0o755)

            config = {
                "paths": {"provider_capabilities": str(root / "provider-capabilities.json")},
                "provider_auth": {
                    "probe_interval_seconds": 900,
                    "probe_timeout_seconds": 0.3,
                },
                "providers": {
                    "codex2": {
                        "delivery_mode": "codex",
                        "codex": {"cli": str(fake_cli), "codex_home": str(codex_home)},
                    }
                },
            }

            pipe_r, pipe_w = os.pipe()
            saved_stdin = os.dup(0)
            try:
                os.dup2(pipe_r, 0)

                # 1. With fix: _codex_auth_probe closes child stdin (DEVNULL).
                # Fake CLI does not block on inherited fd 0, outputs OK promptly.
                probe = provider_permissions._codex_auth_probe(
                    config, "codex2", str(fake_cli)
                )
                self.assertTrue(probe["ready"])
                self.assertEqual(probe["status"], "ready")

                # Verify endpoint health record becomes healthy
                health = provider_health.apply_probe(
                    provider_health.empty_delivery_health(),
                    endpoint_id="codex2_1",
                    account_id="codex2",
                    probe=probe,
                )
                endpoint_entry = provider_health.endpoint_health_entry(health, "codex2_1")
                self.assertEqual(endpoint_entry["state"], "healthy")

                # 2. Without fix: simulate unpatched probe where run_command does NOT pass DEVNULL
                # but inherits parent fd 0 (the unclosed pipe), causing fake CLI to block until timeout.
                def unpatched_run_command(cmd, timeout=None, env=None, **kwargs):
                    return subprocess.run(
                        cmd,
                        cwd=str(common.ROOT),
                        capture_output=True,
                        text=True,
                        timeout=timeout,
                        env=env,
                        stdin=None,
                    )

                with mock.patch.object(
                    provider_permissions, "run_command", side_effect=unpatched_run_command
                ):
                    unpatched_probe = provider_permissions._codex_auth_probe(
                        config, "codex2", str(fake_cli)
                    )
                self.assertFalse(unpatched_probe["ready"])
                self.assertEqual(unpatched_probe["status"], "probe_timeout")
                self.assertIn("timed out", unpatched_probe["error"])

            finally:
                os.dup2(saved_stdin, 0)
                os.close(saved_stdin)
                os.close(pipe_r)
                os.close(pipe_w)

    def test_antigravity_aliases_sharing_a_token_share_one_probe(self) -> None:
        """Five aliases on one OAuth token are one quota account, not five lanes."""
        config = {
            "providers": {
                "antigravity": {"delivery_mode": "antigravity", "antigravity": {"cli": "agy"}},
                "antigravity1-1": {"delivery_mode": "antigravity", "antigravity": {"cli": "agy"}},
                "antigravity1-2": {"delivery_mode": "antigravity", "antigravity": {"cli": "agy"}},
                "antigravity2": {
                    "delivery_mode": "antigravity",
                    "antigravity": {"cli": "agy", "home": "/tmp/pantheon-test-agy2"},
                },
            }
        }
        probed: list[str] = []

        def fake_probe(_config: dict, provider_id: str, _binary: str | None) -> dict:
            probed.append(provider_id)
            quota_dead = provider_id != "antigravity2"
            return {
                "provider": provider_id,
                "kind": "antigravity",
                "ready": not quota_dead,
                "status": "quota_reached" if quota_dead else "ready",
                "method": "agy_prompt_oauth",
                "error": "Individual quota reached" if quota_dead else None,
                "checked_at": "2026-07-27T18:04:00Z",
                "last_auth_probe_at": "2026-07-27T18:04:00Z",
                "source": "live",
            }

        with (
            mock.patch.object(
                provider_permissions, "command_exists", side_effect=lambda cmd: "/usr/bin/agy"
            ),
            mock.patch.object(provider_permissions, "_antigravity_auth_probe", side_effect=fake_probe),
        ):
            reports = provider_permissions._antigravity_provider_reports(
                config, ["antigravity", "antigravity1-1", "antigravity1-2", "antigravity2"]
            )

        # One live probe per credential group, not one per alias.
        self.assertEqual(probed, ["antigravity", "antigravity2"])

        shared_group = reports["antigravity"]["account_group"]
        for alias in ("antigravity", "antigravity1-1", "antigravity1-2"):
            self.assertEqual(reports[alias]["account_group"], shared_group)
            self.assertFalse(reports[alias]["auth_ready"], alias)
            self.assertFalse(reports[alias]["local_cli_worker_supported"], alias)
            self.assertFalse(reports[alias]["supports_auto_approve"], alias)
        self.assertEqual(reports["antigravity1-1"]["auth_probe"]["shared_with"], "antigravity")

        # A genuinely separate credential home keeps its own capacity.
        self.assertNotEqual(reports["antigravity2"]["account_group"], shared_group)
        self.assertTrue(reports["antigravity2"]["auth_ready"])

    def test_antigravity_declared_quota_group_shares_capacity(self) -> None:
        config = {
            "providers": {
                "antigravityA": {
                    "delivery_mode": "antigravity",
                    "quota_group": "shared_pool",
                    "antigravity": {"cli": "agy", "home": "/tmp/pantheon-test-agy-a"},
                },
                "antigravityB": {
                    "delivery_mode": "antigravity",
                    "quota_group": "shared_pool",
                    "antigravity": {"cli": "agy", "home": "/tmp/pantheon-test-agy-b"},
                },
            }
        }
        probed: list[str] = []

        def fake_probe(_config: dict, provider_id: str, _binary: str | None) -> dict:
            probed.append(provider_id)
            return {
                "provider": provider_id,
                "kind": "antigravity",
                "ready": False,
                "status": "quota_reached",
                "method": "agy_prompt_oauth",
                "error": "Individual quota reached",
                "checked_at": "2026-07-27T18:04:00Z",
                "last_auth_probe_at": "2026-07-27T18:04:00Z",
                "source": "live",
            }

        with (
            mock.patch.object(
                provider_permissions, "command_exists", side_effect=lambda cmd: "/usr/bin/agy"
            ),
            mock.patch.object(provider_permissions, "_antigravity_auth_probe", side_effect=fake_probe),
        ):
            reports = provider_permissions._antigravity_provider_reports(
                config, ["antigravityA", "antigravityB"]
            )

        # Different homes, but one declared quota group: one probe, one capacity.
        self.assertEqual(probed, ["antigravityA"])
        self.assertEqual(
            reports["antigravityA"]["account_group"], reports["antigravityB"]["account_group"]
        )
        self.assertFalse(reports["antigravityB"]["supports_auto_approve"])


class PermissionBrokerCommandTest(unittest.TestCase):
    def test_force_push_is_denied(self) -> None:
        command = "git push --force origin HEAD"

        self.assertEqual(permission_broker.classify_command(command), "deny")

    def test_finalize_commit_sequence_is_auto_allowed(self) -> None:
        command = (
            "git add ai-status.json ai-activity-log.jsonl current-work.md && "
            "git commit -m \"BG-006 finalize\""
        )
        config = {"agents": {"claude": {"display_name": "Claude"}}}
        runtime_state = {
            "workers": {
                "run-123": {
                    "task_id": "BG-006",
                    "request_snapshot": {"reason": "owned_finalize_dispatch"},
                }
            }
        }
        status_state = {
            "tasks": [
                {
                    "id": "BG-006",
                    "owner": "Claude",
                    "reviewer": "Codex",
                    "status": "review_approved",
                }
            ]
        }

        with (
            mock.patch.dict(
                permission_broker.os.environ,
                {"ORCH_RUN_ID": "run-123", "ORCH_TASK_ID": "BG-006", "ORCH_AGENT_ID": "claude"},
                clear=False,
            ),
            mock.patch.object(permission_broker, "load_runtime_state", return_value=runtime_state),
            mock.patch.object(permission_broker, "load_status", return_value=status_state),
        ):
            evaluation = permission_broker.evaluate_tool_request("Bash", {"command": command}, config)

        self.assertEqual(evaluation["decision"], "allow")
        self.assertEqual(evaluation["risk_class"], "repo_finalize_git")
        self.assertIn("BG-006", evaluation["reason"])

    def test_finalize_heredoc_commit_sequence_with_stderr_merge_is_auto_allowed(self) -> None:
        command = """git add docs/operations/postgres-cutoff-wave3-runbook.md && git commit -m "$(cat <<'EOF'
SVC-BLUEPRINT-POSTGRES-CUTOFF-WAVE3: owner closeout finalization

LLM-Agent: Claude
Task-ID: SVC-BLUEPRINT-POSTGRES-CUTOFF-WAVE3
Reviewer: Codex
EOF
)\" 2>&1"""
        config = {"agents": {"claude": {"display_name": "Claude"}}}
        runtime_state = {
            "workers": {
                "run-123": {
                    "task_id": "SVC-BLUEPRINT-POSTGRES-CUTOFF-WAVE3",
                    "request_snapshot": {"reason": "owned_finalize_dispatch"},
                }
            }
        }
        status_state = {
            "tasks": [
                {
                    "id": "SVC-BLUEPRINT-POSTGRES-CUTOFF-WAVE3",
                    "owner": "Claude",
                    "reviewer": "Codex",
                    "status": "review_approved",
                }
            ]
        }

        with (
            mock.patch.dict(
                permission_broker.os.environ,
                {
                    "ORCH_RUN_ID": "run-123",
                    "ORCH_TASK_ID": "SVC-BLUEPRINT-POSTGRES-CUTOFF-WAVE3",
                    "ORCH_AGENT_ID": "claude",
                },
                clear=False,
            ),
            mock.patch.object(permission_broker, "load_runtime_state", return_value=runtime_state),
            mock.patch.object(permission_broker, "load_status", return_value=status_state),
        ):
            evaluation = permission_broker.evaluate_tool_request("Bash", {"command": command}, config)

        self.assertEqual(evaluation["decision"], "allow")
        self.assertEqual(evaluation["risk_class"], "repo_finalize_git")
        self.assertIn("SVC-BLUEPRINT-POSTGRES-CUTOFF-WAVE3", evaluation["reason"])

    def test_non_finalize_commit_follows_safe_bash_classification(self) -> None:
        command = "git add ai-status.json && git commit -m \"BG-006 finalize\""

        with (
            mock.patch.dict(
                permission_broker.os.environ,
                {"ORCH_RUN_ID": "run-123", "ORCH_TASK_ID": "BG-006", "ORCH_AGENT_ID": "claude"},
                clear=False,
            ),
            mock.patch.object(permission_broker, "load_runtime_state", return_value={}),
            mock.patch.object(permission_broker, "load_status", return_value={"tasks": []}),
        ):
            evaluation = permission_broker.evaluate_tool_request("Bash", {"command": command}, {})

        self.assertEqual(evaluation["decision"], "allow")
        self.assertEqual(evaluation["risk_class"], "safe_bash")


if __name__ == "__main__":
    unittest.main()
