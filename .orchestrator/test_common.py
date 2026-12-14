#!/usr/bin/env python3
from __future__ import annotations

import copy
import gzip
import hashlib
import json
import multiprocessing
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
import unittest
import uuid
from itertools import islice
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError

import common


class StatusCommandRepositoryConfigTests(unittest.TestCase):
    def test_expected_remote_uses_coordination_registry(self) -> None:
        config = {
            "coordination": {
                "repositories": {
                    "pantheon": {"repo": "example/pantheon-fork"}
                }
            }
        }

        self.assertEqual(
            common.status_command_expected_remote(config),
            "example/pantheon-fork",
        )

    def test_expected_remote_has_pantheon_default(self) -> None:
        self.assertEqual(
            common.status_command_expected_remote({}),
            "ajoe734/pantheon",
        )


class WorkerSpawnAuthorityBoundaryTests(unittest.TestCase):
    def test_final_spawn_boundary_removes_control_plane_signing_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            log_path = Path(tmpdir) / "worker.log"
            fake_process = mock.Mock(pid=321)
            with mock.patch.object(
                common.subprocess,
                "Popen",
                return_value=fake_process,
            ) as popen:
                common.spawn_background_process(
                    ["worker"],
                    log_path=log_path,
                    env={
                        "BRIDGE_SIGNING_KEY": "bridge-secret",
                        "BRIDGE_SIGNING_PUBLIC_KEYS_JSON": "{}",
                    },
                    runner_enabled=False,
                )
            spawned_env = popen.call_args.kwargs["env"]
            self.assertNotIn("BRIDGE_SIGNING_KEY", spawned_env)
            self.assertIn("BRIDGE_SIGNING_PUBLIC_KEYS_JSON", spawned_env)


def _sigkill_during_activity_rotation(log_path: str, point: str) -> None:
    os.environ["LOOP_TEST_ACTIVITY_ROTATION_SIGKILL_AFTER"] = point
    common.write_activity_log(
        {
            "paths": {
                "activity_log": log_path,
                "activity_log_rotate_bytes": 1,
            }
        },
        {
            "event_id": "child-event-must-not-commit",
            "type": "rotation_test",
        },
    )


def _probe_forked_stable_lock(lock_path: str, connection) -> None:
    try:
        with common.stable_sidecar_lock(
            lock_path,
            plane="task_state",
            shared=False,
            nonblocking=True,
        ):
            connection.send("acquired")
    except BlockingIOError:
        connection.send("blocked")
    finally:
        connection.close()


class RuntimeLogPathTests(unittest.TestCase):
    def test_governed_runtime_logs_use_external_status_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            status_root = Path(tmpdir) / "status-root"
            candidate_orchestrator = Path(tmpdir) / "candidate" / ".orchestrator"
            with mock.patch.dict(
                os.environ,
                {"PANTHEON_STATUS_ROOT": str(status_root)},
                clear=False,
            ), mock.patch.object(common, "ORCHESTRATOR_DIR", candidate_orchestrator):
                log_path = common.runtime_log_path("codex", "Codex2")

        self.assertEqual(log_path.parent, status_root / ".orchestrator" / "logs")
        self.assertNotIn(candidate_orchestrator, log_path.parents)

    def test_governed_runtime_evidence_uses_external_status_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            status_root = Path(tmpdir) / "status-root"
            candidate_orchestrator = Path(tmpdir) / "candidate" / ".orchestrator"
            with mock.patch.dict(
                os.environ,
                {"PANTHEON_STATUS_ROOT": str(status_root)},
                clear=False,
            ), mock.patch.object(common, "ORCHESTRATOR_DIR", candidate_orchestrator):
                evidence_path = common.evidence_dir({})

        self.assertEqual(evidence_path, status_root / ".orchestrator" / "evidence")
        self.assertNotIn(candidate_orchestrator, evidence_path.parents)

    def test_local_runtime_logs_keep_repository_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            orchestrator_dir = Path(tmpdir) / ".orchestrator"
            with mock.patch.dict(
                os.environ,
                {"PANTHEON_STATUS_ROOT": ""},
                clear=False,
            ), mock.patch.object(common, "ORCHESTRATOR_DIR", orchestrator_dir):
                log_path = common.runtime_log_path("codex", "Codex2")

        self.assertEqual(log_path.parent, orchestrator_dir / "logs")

    def test_governed_runtime_logs_use_config_status_root_without_environment(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            status_root = Path(tmpdir) / "status-root"
            candidate_orchestrator = Path(tmpdir) / "candidate" / ".orchestrator"
            config = {"paths": {"status_file": str(status_root / "ai-status.json")}}
            with mock.patch.dict(
                os.environ,
                {"PANTHEON_STATUS_ROOT": ""},
                clear=False,
            ), mock.patch.object(common, "ORCHESTRATOR_DIR", candidate_orchestrator):
                log_path = common.runtime_log_path(
                    "codex", "Codex2", config=config
                )

        self.assertEqual(log_path.parent, status_root / ".orchestrator" / "logs")
        self.assertNotIn(candidate_orchestrator, log_path.parents)

    def test_local_runtime_evidence_keeps_repository_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            orchestrator_dir = Path(tmpdir) / ".orchestrator"
            with mock.patch.dict(
                os.environ,
                {"PANTHEON_STATUS_ROOT": ""},
                clear=False,
            ), mock.patch.object(common, "ORCHESTRATOR_DIR", orchestrator_dir):
                evidence_path = common.evidence_dir({})

        self.assertEqual(evidence_path, orchestrator_dir / "evidence")


class AgentConfigurationTests(unittest.TestCase):
    def test_registered_agent_keeps_its_explicit_delivery_identity(self) -> None:
        agent = common.agent_config_for(
            {
                "agents": {
                    "codex2": {
                        "provider": "codex_shared",
                        "adapter": "codex",
                    }
                }
            },
            "Codex2",
        )

        self.assertEqual(agent["id"], "codex2")
        self.assertEqual(agent["provider"], "codex_shared")
        self.assertEqual(agent["adapter"], "codex")

    def test_unregistered_agent_fails_closed_without_provider_inference(self) -> None:
        with self.assertRaisesRegex(
            ValueError,
            "agent configuration is required for delivery identity: 'codex2'",
        ):
            common.agent_config_for({"agents": {}}, "Codex2")


class JsonLoadResilienceTests(unittest.TestCase):
    def test_load_json_still_allows_empty_optional_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "optional.json"
            path.write_text("", encoding="utf-8")

            result = common.load_json(path, default={"fallback": True})

        self.assertEqual(result, {"fallback": True})

    def test_load_status_rejects_empty_authoritative_journal(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            status_file = Path(tmpdir) / "ai-status.json"
            status_file.write_text("", encoding="utf-8")
            event_log = Path(tmpdir).parent / f"{Path(tmpdir).name}-runtime" / "task-state-events.jsonl"

            with self.assertRaisesRegex(RuntimeError, "journal is empty"):
                common.load_status(
                    {
                        "paths": {"status_file": str(status_file)},
                        "task_state_store": {
                            "mode": "authoritative",
                            "event_log": str(event_log),
                        },
                    }
                )

    def test_ai_status_rejects_empty_journal_without_initializing_projection(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmpdir:
            status_root = Path(tmpdir) / "status"
            status_root.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=status_root, check=True)
            status_file = status_root / "ai-status.json"
            status_file.write_text("", encoding="utf-8")
            env = {key: value for key, value in os.environ.items() if not key.startswith(("PANTHEON_", "ORCH_"))}
            for env_name in (
                "PANTHEON_WORKTREE_ROOT",
                "ORCH_WORKSPACE_PATH",
                "ORCH_RUN_ID",
                "ORCH_TASK_ID",
                "ORCH_RUNNER_STATUS_PATH",
                "ORCH_HEARTBEAT_PATH",
                "PANTHEON_COMMAND_ROOT",
                "PANTHEON_COMMAND_RUNTIME_SHA",
                "PANTHEON_COMMAND_REMOTE",
                "PANTHEON_COMMAND_BASE_REF",
            ):
                env.pop(env_name, None)
            env["PANTHEON_STATUS_ROOT"] = str(status_root)
            env["AI_NAME"] = "Codex2"
            env.update(common.task_state_store_runtime_env({
                "paths": {"status_file": str(status_file)},
                "task_state_store": {"mode": "authoritative", "event_log": str(Path(tmpdir) / "runtime" / "tasks.jsonl")},
            }))


            result = subprocess.run(
                [sys.executable, str(repo_root / "scripts" / "ai_status.py"), "show", "EMPTY"],
                cwd=repo_root,
                env=env,
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
            self.assertEqual(status_file.read_bytes(), b"", "rejected command must not initialize the projection")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Authoritative task-state journal is empty; refusing ai-status.json fallback", result.stderr + result.stdout)

    def test_load_json_retries_after_transient_decode_error(self) -> None:
        payload = {"ok": True}
        with (
            tempfile.NamedTemporaryFile() as source,
            mock.patch.object(Path, "read_text", side_effect=['{"broken": 1}{"extra": 2}', json.dumps(payload)]),
            mock.patch.object(common.time, "sleep") as sleep,
        ):
            result = common.load_json(Path(source.name), default={})

        self.assertEqual(result, payload)
        sleep.assert_called_once()

    def test_load_jsonl_retries_after_transient_decode_error(self) -> None:
        with (
            mock.patch.object(Path, "exists", return_value=True),
            mock.patch.object(
                Path,
                "read_text",
                side_effect=['{"id": 1}{"id": 2}\n', '{"id": 1}\n{"id": 2}\n'],
            ),
            mock.patch.object(common.time, "sleep") as sleep,
        ):
            rows = common.load_jsonl(Path("/tmp/transient.jsonl"))

        self.assertEqual(rows, [{"id": 1}, {"id": 2}])
        sleep.assert_called_once()


class FailureSummaryTests(unittest.TestCase):
    def test_summarize_failure_reason_treats_claude_credit_balance_as_quota(self) -> None:
        result = common.summarize_failure_reason("Credit balance is too low", "Claude")

        self.assertEqual(result["kind"], "quota")
        self.assertEqual(result["summary"], "Credit balance is too low")

    def test_summarize_failure_reason_treats_github_cli_auth_as_tool_auth(self) -> None:
        result = common.summarize_failure_reason("GitHub CLI is not authenticated. Run gh auth login.", "Claude2")

        self.assertEqual(result["kind"], "tool_auth")
        self.assertEqual(result["summary"], "GitHub CLI auth unavailable")

    def test_summarize_failure_reason_treats_codex_usage_limit_as_quota(self) -> None:
        result = common.summarize_failure_reason(
            "ERROR: You've hit your usage limit. Visit https://chatgpt.com/codex/settings/usage to purchase more credits or try again at 7:00 PM.",
            "Codex",
        )

        self.assertEqual(result["kind"], "quota")
        self.assertEqual(result["summary"], "Codex usage limit reached")

    def test_summarize_failure_reason_treats_codex_revoked_token_as_auth(self) -> None:
        for reason in (
            "ERROR: Your access token could not be refreshed because your refresh token was revoked. Please log out and sign in again.",
            'Failed to refresh token: 401 Unauthorized: {"error": {"code": "refresh_token_invalidated"}}',
            '{"error": {"message": "Your authentication token has been invalidated.", "code": "token_invalidated", "status": 401}}',
            "codex_api::endpoint::responses_websocket: failed to connect to websocket: HTTP error: 401 Unauthorized",
        ):
            with self.subTest(reason=reason):
                result = common.summarize_failure_reason(reason, "Codex2")
                self.assertEqual(result["kind"], "auth")
                self.assertEqual(result["summary"], "Authentication failure")

    def test_summarize_failure_reason_does_not_treat_bare_401_narrative_as_auth(self) -> None:
        # A chair narrative that merely mentions a 401 must not be misclassified.
        result = common.summarize_failure_reason(
            "The chair noted the BFF returned a 401 for the unauthenticated probe, which is expected.",
            "Claude",
        )

        self.assertNotEqual(result["kind"], "auth")


class GithubCliEnvTests(unittest.TestCase):
    def test_preserve_github_cli_auth_env_keeps_source_config_when_home_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            gh_config = root / ".config" / "gh"
            gh_config.mkdir(parents=True)
            env = {"HOME": str(root / ".claude2")}

            common.preserve_github_cli_auth_env(env, {"HOME": str(root)})

        self.assertEqual(env["GH_CONFIG_DIR"], str(gh_config))

    def test_preserve_github_cli_auth_env_respects_explicit_config_dir(self) -> None:
        env = {"GH_CONFIG_DIR": "~/custom-gh"}

        common.preserve_github_cli_auth_env(env, {"HOME": "/tmp/ignored"})

        self.assertEqual(env["GH_CONFIG_DIR"], str(Path("~/custom-gh").expanduser()))

    def test_preserve_github_cli_auth_env_unset_git_config_count(self) -> None:
        env = {}
        common.preserve_github_cli_auth_env(env, {"HOME": "/tmp/test"})

        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(env["GIT_ASKPASS"], "")
        self.assertEqual(env["SSH_ASKPASS"], "")
        self.assertEqual(env["GIT_CONFIG_COUNT"], "1")
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "credential.https://github.com.helper")
        self.assertEqual(env["GIT_CONFIG_VALUE_0"], "!gh auth git-credential")

    def test_preserve_github_cli_auth_env_zero_git_config_count(self) -> None:
        env = {"GIT_CONFIG_COUNT": "0"}
        common.preserve_github_cli_auth_env(env, {"HOME": "/tmp/test"})

        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(env["GIT_ASKPASS"], "")
        self.assertEqual(env["SSH_ASKPASS"], "")
        self.assertEqual(env["GIT_CONFIG_COUNT"], "1")
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "credential.https://github.com.helper")
        self.assertEqual(env["GIT_CONFIG_VALUE_0"], "!gh auth git-credential")

    def test_preserve_github_cli_auth_env_populated_with_noncredential_entries(self) -> None:
        env = {
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "user.name",
            "GIT_CONFIG_VALUE_0": "Alice",
            "GIT_CONFIG_KEY_1": "init.defaultBranch",
            "GIT_CONFIG_VALUE_1": "main",
        }
        common.preserve_github_cli_auth_env(env, {"HOME": "/tmp/test"})

        self.assertEqual(env["GIT_CONFIG_COUNT"], "3")
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "user.name")
        self.assertEqual(env["GIT_CONFIG_VALUE_0"], "Alice")
        self.assertEqual(env["GIT_CONFIG_KEY_1"], "init.defaultBranch")
        self.assertEqual(env["GIT_CONFIG_VALUE_1"], "main")
        self.assertEqual(env["GIT_CONFIG_KEY_2"], "credential.https://github.com.helper")
        self.assertEqual(env["GIT_CONFIG_VALUE_2"], "!gh auth git-credential")

    def test_preserve_github_cli_auth_env_explicit_and_xdg_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            xdg = root / "xdg"
            gh_dir = xdg / "gh"
            gh_dir.mkdir(parents=True)

            env = {}
            common.preserve_github_cli_auth_env(env, {"XDG_CONFIG_HOME": str(xdg)})
            self.assertEqual(env["GH_CONFIG_DIR"], str(gh_dir))

        env2 = {}
        common.preserve_github_cli_auth_env(env2, {"GH_CONFIG_DIR": "~/explicit-source-gh"})
        self.assertEqual(env2["GH_CONFIG_DIR"], str(Path("~/explicit-source-gh").expanduser()))

    def test_preserve_github_cli_auth_env_repeated_preparation_stable(self) -> None:
        env = {}
        common.preserve_github_cli_auth_env(env, {"HOME": "/tmp/test"})
        snapshot = dict(env)

        common.preserve_github_cli_auth_env(env, {"HOME": "/tmp/test"})
        self.assertEqual(env, snapshot)
        self.assertEqual(env["GIT_CONFIG_COUNT"], "1")

    def test_preserve_github_cli_auth_env_existing_github_helper_preserved(self) -> None:
        # Explicit GitHub helper
        env1 = {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "credential.https://github.com.helper",
            "GIT_CONFIG_VALUE_0": "!custom-gh-helper",
        }
        common.preserve_github_cli_auth_env(env1, {"HOME": "/tmp/test"})
        self.assertEqual(env1["GIT_CONFIG_COUNT"], "1")
        self.assertEqual(env1["GIT_CONFIG_KEY_0"], "credential.https://github.com.helper")
        self.assertEqual(env1["GIT_CONFIG_VALUE_0"], "!custom-gh-helper")

        # Explicit GitHub empty reset
        env2 = {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "credential.https://github.com.helper",
            "GIT_CONFIG_VALUE_0": "",
        }
        common.preserve_github_cli_auth_env(env2, {"HOME": "/tmp/test"})
        self.assertEqual(env2["GIT_CONFIG_COUNT"], "1")
        self.assertEqual(env2["GIT_CONFIG_KEY_0"], "credential.https://github.com.helper")
        self.assertEqual(env2["GIT_CONFIG_VALUE_0"], "")

        # Explicit generic helper
        env3 = {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "credential.helper",
            "GIT_CONFIG_VALUE_0": "!custom-generic-helper",
        }
        common.preserve_github_cli_auth_env(env3, {"HOME": "/tmp/test"})
        self.assertEqual(env3["GIT_CONFIG_COUNT"], "1")
        self.assertEqual(env3["GIT_CONFIG_KEY_0"], "credential.helper")
        self.assertEqual(env3["GIT_CONFIG_VALUE_0"], "!custom-generic-helper")

        # Explicit generic empty reset
        env4 = {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "credential.helper",
            "GIT_CONFIG_VALUE_0": "",
        }
        common.preserve_github_cli_auth_env(env4, {"HOME": "/tmp/test"})
        self.assertEqual(env4["GIT_CONFIG_COUNT"], "1")
        self.assertEqual(env4["GIT_CONFIG_KEY_0"], "credential.helper")
        self.assertEqual(env4["GIT_CONFIG_VALUE_0"], "")

    def test_preserve_github_cli_auth_env_unrelated_host_helper_preserved(self) -> None:
        env = {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "credential.https://gitlab.com.helper",
            "GIT_CONFIG_VALUE_0": "gitlab-helper",
        }
        common.preserve_github_cli_auth_env(env, {"HOME": "/tmp/test"})

        self.assertEqual(env["GIT_CONFIG_COUNT"], "2")
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "credential.https://gitlab.com.helper")
        self.assertEqual(env["GIT_CONFIG_VALUE_0"], "gitlab-helper")
        self.assertEqual(env["GIT_CONFIG_KEY_1"], "credential.https://github.com.helper")
        self.assertEqual(env["GIT_CONFIG_VALUE_1"], "!gh auth git-credential")

    def test_preserve_github_cli_auth_env_prompt_free_background_route(self) -> None:
        # 1. Inherited GIT_ASKPASS and SSH_ASKPASS neutralized to empty
        env = {}
        inherited = {
            "GIT_ASKPASS": "/usr/lib/ssh/ssh-askpass",
            "SSH_ASKPASS": "/usr/lib/ssh/ssh-askpass",
            "HOME": "/tmp/test",
        }
        common.preserve_github_cli_auth_env(env, inherited)
        self.assertEqual(env["GIT_ASKPASS"], "")
        self.assertEqual(env["SSH_ASKPASS"], "")
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")

        # 2. Supported PAT askpass policy preserved
        env_pat = {
            "PANTHEON_WORKER_GIT_ASKPASS": "/secure/pat-askpass",
            "GIT_ASKPASS": "/secure/pat-askpass",
        }
        common.preserve_github_cli_auth_env(env_pat, {"HOME": "/tmp/test"})
        self.assertEqual(env_pat["GIT_ASKPASS"], "/secure/pat-askpass")

        # 3. Caller explicit core.askPass respected
        env_core = {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.askPass",
            "GIT_CONFIG_VALUE_0": "/custom/askpass",
        }
        common.preserve_github_cli_auth_env(env_core, {"HOME": "/tmp/test"})
        self.assertNotIn("GIT_ASKPASS", env_core)

    def test_preserve_github_cli_auth_env_malformed_indexed_config_rejected(self) -> None:
        # non-integer count
        with self.assertRaises(ValueError) as cm:
            common.preserve_github_cli_auth_env({"GIT_CONFIG_COUNT": "secret_abc_123"})
        self.assertNotIn("secret_abc_123", str(cm.exception))
        self.assertIn("non-negative integer", str(cm.exception))

        # negative count
        with self.assertRaises(ValueError):
            common.preserve_github_cli_auth_env({"GIT_CONFIG_COUNT": "-1"})

        # count with a trailing newline: a stripped-copy check would accept this,
        # but real Git parses the raw env value and rejects the embedded newline.
        with self.assertRaises(ValueError) as cm:
            common.preserve_github_cli_auth_env({
                "GIT_CONFIG_COUNT": "1\n",
                "GIT_CONFIG_KEY_0": "credential.helper",
                "GIT_CONFIG_VALUE_0": "",
            })
        self.assertIn("non-negative integer", str(cm.exception))

        # count using a non-ASCII decimal digit (U+0661 ARABIC-INDIC DIGIT ONE):
        # str.isdigit() and int() both accept it, but real Git only understands
        # ASCII digits.
        with self.assertRaises(ValueError):
            common.preserve_github_cli_auth_env({
                "GIT_CONFIG_COUNT": "١",
                "GIT_CONFIG_KEY_0": "credential.helper",
                "GIT_CONFIG_VALUE_0": "",
            })

        # count using a non-ASCII digit with no int() equivalent (U+00B2
        # SUPERSCRIPT TWO): str.isdigit() is True but int() raises ValueError;
        # that raw exception must not escape preparation uncaught.
        with self.assertRaises(ValueError):
            common.preserve_github_cli_auth_env({
                "GIT_CONFIG_COUNT": "²",
                "GIT_CONFIG_KEY_0": "credential.helper",
                "GIT_CONFIG_VALUE_0": "",
            })

        # Real Git execution regressions proving each malformed count, if it had
        # reached Git unrejected, would exit 128 rather than silently working.
        for malformed_count in ("1\n", "١", "²"):
            real_git_count_proc = subprocess.run(
                ["git", "config", "--list"],
                capture_output=True,
                text=True,
                env={
                    "PATH": os.environ.get("PATH", ""),
                    "GIT_CONFIG_COUNT": malformed_count,
                    "GIT_CONFIG_KEY_0": "credential.helper",
                    "GIT_CONFIG_VALUE_0": "",
                },
            )
            self.assertEqual(real_git_count_proc.returncode, 128)

        # missing key
        with self.assertRaises(ValueError) as cm:
            common.preserve_github_cli_auth_env({
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_VALUE_0": "super_secret_token",
            })
        self.assertNotIn("super_secret_token", str(cm.exception))
        self.assertIn("missing GIT_CONFIG_KEY_0", str(cm.exception))

        # blank key
        with self.assertRaises(ValueError):
            common.preserve_github_cli_auth_env({
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "  ",
                "GIT_CONFIG_VALUE_0": "val",
            })

        # malformed key syntax - no section dot (Requirement 2)
        with self.assertRaises(ValueError) as cm:
            common.preserve_github_cli_auth_env({
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "synthetic-invalid-sensitive-key",
                "GIT_CONFIG_VALUE_0": "synthetic-value",
            })
        self.assertNotIn("synthetic-invalid-sensitive-key", str(cm.exception))
        self.assertNotIn("synthetic-value", str(cm.exception))
        self.assertIn("invalid key syntax in GIT_CONFIG_KEY_0", str(cm.exception))

        # malformed key syntax - invalid characters (underscores in section or variable)
        with self.assertRaises(ValueError) as cm:
            common.preserve_github_cli_auth_env({
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "user.name_with_underscore",
                "GIT_CONFIG_VALUE_0": "val",
            })
        self.assertNotIn("user.name_with_underscore", str(cm.exception))
        self.assertIn("invalid key syntax in GIT_CONFIG_KEY_0", str(cm.exception))

        with self.assertRaises(ValueError) as cm:
            common.preserve_github_cli_auth_env({
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "user_section.name",
                "GIT_CONFIG_VALUE_0": "val",
            })
        self.assertNotIn("user_section.name", str(cm.exception))
        self.assertIn("invalid key syntax in GIT_CONFIG_KEY_0", str(cm.exception))

        # missing value
        with self.assertRaises(ValueError):
            common.preserve_github_cli_auth_env({
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "user.name",
            })

        # invalid value syntax (null byte)
        with self.assertRaises(ValueError) as cm:
            common.preserve_github_cli_auth_env({
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "user.name",
                "GIT_CONFIG_VALUE_0": "val\0sensitive",
            })
        self.assertNotIn("sensitive", str(cm.exception))
        self.assertIn("invalid value syntax in GIT_CONFIG_VALUE_0", str(cm.exception))

        # stray key without count
        with self.assertRaises(ValueError) as cm:
            common.preserve_github_cli_auth_env({"GIT_CONFIG_KEY_0": "user.name"})
        self.assertIn("GIT_CONFIG_COUNT is unset", str(cm.exception))

        # Real Git execution regression proving real Git prints raw invalid key on exit 128
        real_git_proc = subprocess.run(
            ["git", "status"],
            capture_output=True,
            text=True,
            env={
                "PATH": os.environ.get("PATH", ""),
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "synthetic-invalid-sensitive-key",
                "GIT_CONFIG_VALUE_0": "synthetic-value",
            },
        )
        self.assertEqual(real_git_proc.returncode, 128)
        self.assertIn("synthetic-invalid-sensitive-key", real_git_proc.stderr)
        self.assertIn("key does not contain a section", real_git_proc.stderr)

        # malformed key syntax - leading whitespace must be rejected by preparation
        # itself, not merely by a stripped copy used only for validation, or real
        # Git ends up invoked with the raw whitespace-prefixed key and exits 128.
        with self.assertRaises(ValueError) as cm:
            common.preserve_github_cli_auth_env({
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": " user.name",
                "GIT_CONFIG_VALUE_0": "synthetic-sensitive-value",
            })
        self.assertNotIn("synthetic-sensitive-value", str(cm.exception))
        self.assertIn("invalid key syntax in GIT_CONFIG_KEY_0", str(cm.exception))

        # malformed key syntax - trailing newline must be rejected the same way
        with self.assertRaises(ValueError) as cm:
            common.preserve_github_cli_auth_env({
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "http.https://synthetic-sensitive.example/.extraheader\n",
                "GIT_CONFIG_VALUE_0": "synthetic-sensitive-value",
            })
        self.assertNotIn("synthetic-sensitive-value", str(cm.exception))
        self.assertIn("invalid key syntax in GIT_CONFIG_KEY_0", str(cm.exception))

        # Real Git execution regressions proving the whitespace/newline-malformed key
        # never reaches Git as a raw indexed config value once preparation rejects it.
        real_git_ws_proc = subprocess.run(
            ["git", "status"],
            capture_output=True,
            text=True,
            env={
                "PATH": os.environ.get("PATH", ""),
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": " user.name",
                "GIT_CONFIG_VALUE_0": "synthetic-value",
            },
        )
        self.assertEqual(real_git_ws_proc.returncode, 128)

        real_git_nl_proc = subprocess.run(
            ["git", "status"],
            capture_output=True,
            text=True,
            env={
                "PATH": os.environ.get("PATH", ""),
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "http.https://synthetic-sensitive.example/.extraheader\n",
                "GIT_CONFIG_VALUE_0": "synthetic-value",
            },
        )
        self.assertEqual(real_git_nl_proc.returncode, 128)

    def test_git_credential_real_subprocess_consumption_and_prompt_free_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            mock_gh = bin_dir / "gh"
            mock_gh.write_text(
                "#!/bin/sh\n"
                "if [ \"$1\" = \"auth\" ] && [ \"$2\" = \"git-credential\" ] && [ \"$3\" = \"get\" ]; then\n"
                "  echo \"username=synthetic-gh-user\"\n"
                "  echo \"password=synthetic-gh-token\"\n"
                "  exit 0\n"
                "fi\n"
                "exit 1\n",
                encoding="utf-8",
            )
            mock_gh.chmod(0o755)

            mock_gitlab = bin_dir / "git-credential-gitlab"
            mock_gitlab.write_text(
                "#!/bin/sh\n"
                "if [ \"$1\" = \"get\" ]; then\n"
                "  echo \"username=synthetic-gitlab-user\"\n"
                "  echo \"password=synthetic-gitlab-pass\"\n"
                "  exit 0\n"
                "fi\n"
                "exit 1\n",
                encoding="utf-8",
            )
            mock_gitlab.chmod(0o755)

            env = {
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_SYSTEM": os.devnull,
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "credential.https://gitlab.com.helper",
                "GIT_CONFIG_VALUE_0": "gitlab",
            }
            common.preserve_github_cli_auth_env(env, {"HOME": str(tmp)})

            # 1. GitHub credential fill invokes the synthetic gh helper
            proc_gh = subprocess.run(
                ["git", "credential", "fill"],
                input="protocol=https\nhost=github.com\n\n",
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(proc_gh.returncode, 0, proc_gh.stderr)
            self.assertIn("username=synthetic-gh-user", proc_gh.stdout)
            self.assertIn("password=synthetic-gh-token", proc_gh.stdout)

            # 2. Unrelated host (gitlab.com) still invokes its preserved helper
            proc_gl = subprocess.run(
                ["git", "credential", "fill"],
                input="protocol=https\nhost=gitlab.com\n\n",
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(proc_gl.returncode, 0, proc_gl.stderr)
            self.assertIn("username=synthetic-gitlab-user", proc_gl.stdout)
            self.assertIn("password=synthetic-gitlab-pass", proc_gl.stdout)

            # 3. Requirement 1: Inherited GIT_ASKPASS/SSH_ASKPASS/core.askPass neutralized; prompt-free failure (exit 128), no hang
            mock_gh.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            marker_file = tmp / "askpass_prompt_marker.txt"
            failing_askpass = bin_dir / "askpass-test"
            failing_askpass.write_text(
                f"#!/bin/sh\necho prompted >> '{marker_file}'\nexit 1\n",
                encoding="utf-8",
            )
            failing_askpass.chmod(0o755)

            inherited_env = {
                "HOME": str(tmp),
                "GIT_ASKPASS": str(failing_askpass),
                "SSH_ASKPASS": str(failing_askpass),
            }
            env_with_inherited = {
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_SYSTEM": os.devnull,
            }
            common.preserve_github_cli_auth_env(env_with_inherited, inherited_env)

            proc_fail = subprocess.run(
                ["git", "credential", "fill"],
                input="protocol=https\nhost=github.com\n\n",
                capture_output=True,
                text=True,
                env=env_with_inherited,
                timeout=5.0,
            )
            self.assertEqual(proc_fail.returncode, 128)
            self.assertIn("terminal prompts disabled", proc_fail.stderr)
            self.assertFalse(marker_file.exists(), "Inherited GIT_ASKPASS program must not be executed")
            self.assertNotIn("synthetic-gh-token", proc_fail.stderr)

            # 4. Requirement 1: Explicit supported credential policy (PANTHEON_WORKER_GIT_ASKPASS) respected
            # even when both the PAT askpass AND the gh helper would independently succeed:
            # the explicit credential choice must win, not be silently overridden by
            # automatic gh credential-helper routing.
            supported_askpass = bin_dir / "worker-pat-askpass"
            supported_askpass.write_text(
                "#!/bin/sh\n"
                "case \"$1\" in\n"
                "  *Username*|*username*) echo \"worker-pat-user\" ;;\n"
                "  *) echo \"worker-pat-token\" ;;\n"
                "esac\n",
                encoding="utf-8",
            )
            supported_askpass.chmod(0o755)
            mock_gh.write_text(
                "#!/bin/sh\n"
                "if [ \"$1\" = \"auth\" ] && [ \"$2\" = \"git-credential\" ] && [ \"$3\" = \"get\" ]; then\n"
                "  echo \"username=synthetic-gh-user\"\n"
                "  echo \"password=synthetic-gh-token\"\n"
                "  exit 0\n"
                "fi\n"
                "exit 1\n",
                encoding="utf-8",
            )
            env_supported = {
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_SYSTEM": os.devnull,
                "PANTHEON_WORKER_GIT_ASKPASS": str(supported_askpass),
                "GIT_ASKPASS": str(supported_askpass),
            }
            common.preserve_github_cli_auth_env(env_supported, {"HOME": str(tmp)})
            self.assertEqual(env_supported["GIT_ASKPASS"], str(supported_askpass))
            self.assertNotIn(
                "GIT_CONFIG_COUNT",
                env_supported,
                "must not auto-inject a gh credential helper when an explicit "
                "supported askpass is configured",
            )
            proc_supp = subprocess.run(
                ["git", "credential", "fill"],
                input="protocol=https\nhost=github.com\n\n",
                capture_output=True,
                text=True,
                env=env_supported,
                timeout=5.0,
            )
            self.assertEqual(proc_supp.returncode, 0, proc_supp.stderr)
            self.assertIn("username=worker-pat-user", proc_supp.stdout)
            self.assertIn("password=worker-pat-token", proc_supp.stdout)
            self.assertNotIn("synthetic-gh-user", proc_supp.stdout)
            self.assertNotIn("synthetic-gh-token", proc_supp.stdout)

            # 4b. Same explicit policy still wins when the gh helper is unusable (fallback case).
            mock_gh.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            env_supported_gh_down = {
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_SYSTEM": os.devnull,
                "PANTHEON_WORKER_GIT_ASKPASS": str(supported_askpass),
                "GIT_ASKPASS": str(supported_askpass),
            }
            common.preserve_github_cli_auth_env(env_supported_gh_down, {"HOME": str(tmp)})
            proc_supp_gh_down = subprocess.run(
                ["git", "credential", "fill"],
                input="protocol=https\nhost=github.com\n\n",
                capture_output=True,
                text=True,
                env=env_supported_gh_down,
                timeout=5.0,
            )
            self.assertEqual(proc_supp_gh_down.returncode, 0, proc_supp_gh_down.stderr)
            self.assertIn("username=worker-pat-user", proc_supp_gh_down.stdout)
            self.assertIn("password=worker-pat-token", proc_supp_gh_down.stdout)

            # 5. Requirement 3: Explicit generic credential.helper empty reset preserved and prevents gh from supplying credentials
            # Restore working synthetic gh
            mock_gh.write_text(
                "#!/bin/sh\n"
                "if [ \"$1\" = \"auth\" ] && [ \"$2\" = \"git-credential\" ] && [ \"$3\" = \"get\" ]; then\n"
                "  echo \"username=gh-leak-user\"\n"
                "  echo \"password=gh-leak-token\"\n"
                "  exit 0\n"
                "fi\n"
                "exit 1\n",
                encoding="utf-8",
            )
            env_reset = {
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_SYSTEM": os.devnull,
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "credential.helper",
                "GIT_CONFIG_VALUE_0": "",
            }
            common.preserve_github_cli_auth_env(env_reset, {"HOME": str(tmp)})
            self.assertEqual(env_reset["GIT_CONFIG_COUNT"], "1")
            self.assertEqual(env_reset["GIT_CONFIG_KEY_0"], "credential.helper")
            self.assertEqual(env_reset["GIT_CONFIG_VALUE_0"], "")

            proc_reset = subprocess.run(
                ["git", "credential", "fill"],
                input="protocol=https\nhost=github.com\n\n",
                capture_output=True,
                text=True,
                env=env_reset,
                timeout=5.0,
            )
            self.assertEqual(proc_reset.returncode, 128)
            self.assertIn("terminal prompts disabled", proc_reset.stderr)
            self.assertNotIn("gh-leak-user", proc_reset.stdout)

            # 6. Requirement 3: Explicit GitHub-specific empty reset preserved
            env_gh_reset = {
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_SYSTEM": os.devnull,
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "credential.https://github.com.helper",
                "GIT_CONFIG_VALUE_0": "",
            }
            common.preserve_github_cli_auth_env(env_gh_reset, {"HOME": str(tmp)})
            self.assertEqual(env_gh_reset["GIT_CONFIG_COUNT"], "1")
            proc_gh_reset = subprocess.run(
                ["git", "credential", "fill"],
                input="protocol=https\nhost=github.com\n\n",
                capture_output=True,
                text=True,
                env=env_gh_reset,
                timeout=5.0,
            )
            self.assertEqual(proc_gh_reset.returncode, 128)
            self.assertIn("terminal prompts disabled", proc_gh_reset.stderr)

            # 7. Requirement 3: Explicit generic helper precedence preserved
            mock_generic_helper = bin_dir / "custom-generic-helper"
            mock_generic_helper.write_text(
                "#!/bin/sh\n"
                "echo \"username=custom-generic-user\"\n"
                "echo \"password=custom-generic-token\"\n"
                "exit 0\n",
                encoding="utf-8",
            )
            mock_generic_helper.chmod(0o755)
            env_generic_helper = {
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_SYSTEM": os.devnull,
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "credential.helper",
                "GIT_CONFIG_VALUE_0": "!custom-generic-helper",
            }
            common.preserve_github_cli_auth_env(env_generic_helper, {"HOME": str(tmp)})
            self.assertEqual(env_generic_helper["GIT_CONFIG_COUNT"], "1")
            proc_gen = subprocess.run(
                ["git", "credential", "fill"],
                input="protocol=https\nhost=github.com\n\n",
                capture_output=True,
                text=True,
                env=env_generic_helper,
                timeout=5.0,
            )
            self.assertEqual(proc_gen.returncode, 0, proc_gen.stderr)
            self.assertIn("username=custom-generic-user", proc_gen.stdout)
            self.assertIn("password=custom-generic-token", proc_gen.stdout)
            self.assertNotIn("gh-leak-user", proc_gen.stdout)

            # 8. Requirement 3: Explicit GitHub-specific custom helper preserved
            mock_custom_gh = bin_dir / "custom-gh-helper"
            mock_custom_gh.write_text(
                "#!/bin/sh\n"
                "echo \"username=custom-github-user\"\n"
                "echo \"password=custom-github-token\"\n"
                "exit 0\n",
                encoding="utf-8",
            )
            mock_custom_gh.chmod(0o755)
            env_custom_gh = {
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_SYSTEM": os.devnull,
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "credential.https://github.com.helper",
                "GIT_CONFIG_VALUE_0": "!custom-gh-helper",
            }
            common.preserve_github_cli_auth_env(env_custom_gh, {"HOME": str(tmp)})
            self.assertEqual(env_custom_gh["GIT_CONFIG_COUNT"], "1")
            proc_cgh = subprocess.run(
                ["git", "credential", "fill"],
                input="protocol=https\nhost=github.com\n\n",
                capture_output=True,
                text=True,
                env=env_custom_gh,
                timeout=5.0,
            )
            self.assertEqual(proc_cgh.returncode, 0, proc_cgh.stderr)
            self.assertIn("username=custom-github-user", proc_cgh.stdout)
            self.assertIn("password=custom-github-token", proc_cgh.stdout)
            self.assertNotIn("gh-leak-user", proc_cgh.stdout)

            # 9. Requirement 1: An explicit indexed core.askPass entry is a deliberate
            # credential choice too, distinct from PANTHEON_WORKER_GIT_ASKPASS. With no
            # credential.helper configured, real `git credential fill` falls back to
            # core.askPass for the identity. A working synthetic gh helper must not be
            # auto-appended and silently switch the resolved identity from the explicit
            # askpass to gh.
            explicit_core_askpass = bin_dir / "explicit-core-askpass"
            explicit_core_askpass.write_text(
                "#!/bin/sh\n"
                "case \"$1\" in\n"
                "  *sername*) echo \"synthetic-explicit-user\" ;;\n"
                "  *) echo \"synthetic-explicit-pass\" ;;\n"
                "esac\n",
                encoding="utf-8",
            )
            explicit_core_askpass.chmod(0o755)
            mock_gh.write_text(
                "#!/bin/sh\n"
                "if [ \"$1\" = \"auth\" ] && [ \"$2\" = \"git-credential\" ] && [ \"$3\" = \"get\" ]; then\n"
                "  echo \"username=synthetic-gh\"\n"
                "  echo \"password=synthetic-gh-token\"\n"
                "  exit 0\n"
                "fi\n"
                "exit 1\n",
                encoding="utf-8",
            )
            env_core_askpass = {
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_SYSTEM": os.devnull,
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "core.askPass",
                "GIT_CONFIG_VALUE_0": str(explicit_core_askpass),
            }

            # Identity before preparation: the explicit core.askPass fallback.
            proc_before = subprocess.run(
                ["git", "credential", "fill"],
                input="protocol=https\nhost=github.com\n\n",
                capture_output=True,
                text=True,
                env=env_core_askpass,
                timeout=5.0,
            )
            self.assertEqual(proc_before.returncode, 0, proc_before.stderr)
            self.assertIn("username=synthetic-explicit-user", proc_before.stdout)

            common.preserve_github_cli_auth_env(env_core_askpass, {"HOME": str(tmp)})
            self.assertEqual(
                env_core_askpass["GIT_CONFIG_COUNT"],
                "1",
                "must not auto-append a gh credential helper when an explicit "
                "indexed core.askPass entry is already configured",
            )
            self.assertNotIn("GIT_ASKPASS", env_core_askpass)

            # Identity after preparation must still be the explicit core.askPass choice.
            proc_after = subprocess.run(
                ["git", "credential", "fill"],
                input="protocol=https\nhost=github.com\n\n",
                capture_output=True,
                text=True,
                env=env_core_askpass,
                timeout=5.0,
            )
            self.assertEqual(proc_after.returncode, 0, proc_after.stderr)
            self.assertIn("username=synthetic-explicit-user", proc_after.stdout)
            self.assertNotIn("synthetic-gh", proc_after.stdout)


class _JsonTokenResponse:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self):
        return json.dumps(
            {"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 3600}
        ).encode("utf-8")


class _SerializationProbe:
    """Counts concurrent entries into a faked network call; no clock is read.

    A caller waits on ``overlap`` (an Event, never asserted). If another caller
    enters while it is inside, ``overlap`` is set and ``max_active`` becomes 2.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active = 0
        self.max_active = 0
        self.calls = 0
        self.overlap = threading.Event()

    def __call__(self, *_args, **_kwargs):
        with self._lock:
            self._active += 1
            self.calls += 1
            self.max_active = max(self.max_active, self._active)
            if self._active > 1:
                self.overlap.set()
        try:
            self.overlap.wait(timeout=0.05)
        finally:
            with self._lock:
                self._active -= 1
        return _JsonTokenResponse()


class ClaudeAuthTests(unittest.TestCase):
    def test_claude_auth_ready_accepts_long_lived_oauth_token_env(self) -> None:
        env = {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-test-token"}

        with (
            mock.patch.object(common, "load_claude_oauth_tokens", return_value=None),
            mock.patch.object(common, "run_command") as run_command,
        ):
            self.assertTrue(common.claude_auth_ready("claude", env=env))

        run_command.assert_not_called()

    def test_claude_auth_ready_refreshes_expired_env_oauth_token(self) -> None:
        env = {"HOME": "/tmp/test-home", "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-old"}
        expired_oauth = {
            "accessToken": "sk-ant-oat01-old",
            "refreshToken": "old-refresh",
            "expiresAt": 1,
            "scopes": ["user:profile"],
        }
        refreshed_oauth = {
            "accessToken": "sk-ant-oat01-new",
            "refreshToken": "new-refresh",
            "expiresAt": int(common.time.time() * 1000) + 3_600_000,
            "scopes": ["user:profile", "user:inference"],
        }
        with (
            mock.patch.object(common, "load_claude_oauth_tokens", return_value=({}, expired_oauth, Path("/tmp/.credentials.json"))),
            mock.patch.object(common, "refresh_claude_oauth_tokens", return_value=refreshed_oauth) as refresh,
            mock.patch.object(common, "run_command") as run_command,
        ):
            self.assertTrue(common.claude_auth_ready("claude", env=env))

        refresh.assert_called_once_with(env, account_lock_key=None, cli_binary="claude")
        run_command.assert_not_called()
        self.assertEqual(env["CLAUDE_CODE_OAUTH_TOKEN"], "sk-ant-oat01-new")

    def test_claude_auth_uses_supplied_identity_for_expired_env_oauth(self) -> None:
        env = {"HOME": "/tmp/test-home", "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-old"}
        status_payload = {"loggedIn": True, "organization": {"orgId": "unit-env-org"}}
        expired_oauth = {
            "accessToken": "sk-ant-oat01-old",
            "refreshToken": "old-refresh",
            "expiresAt": 1,
        }
        refreshed_oauth = {
            "accessToken": "sk-ant-oat01-new",
            "refreshToken": "new-refresh",
            "expiresAt": int(common.time.time() * 1000) + 3_600_000,
        }
        with (
            mock.patch.object(
                common,
                "load_claude_oauth_tokens",
                return_value=({}, expired_oauth, Path("/tmp/.credentials.json")),
            ),
            mock.patch.object(
                common, "refresh_claude_oauth_tokens", return_value=refreshed_oauth
            ) as refresh,
            mock.patch.object(common, "run_command") as run_command,
        ):
            self.assertTrue(
                common.claude_auth_ready(
                    "claude",
                    env=env,
                    account_lock_key="claude2",
                    auth_status_payload=status_payload,
                )
            )

        self.assertEqual(
            refresh.call_args.kwargs["account_lock_key"],
            common.claude_oauth_refresh_lock_key(status_payload, fallback="claude2"),
        )
        run_command.assert_not_called()

    def test_claude_auth_ready_prefers_fresh_credentials_over_stale_env_token(self) -> None:
        env = {"HOME": "/tmp/test-home", "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-old"}
        fresh_oauth = {
            "accessToken": "sk-ant-oat01-new",
            "refreshToken": "new-refresh",
            "expiresAt": int(common.time.time() * 1000) + 3_600_000,
            "scopes": ["user:profile", "user:inference"],
        }
        with (
            mock.patch.object(common, "load_claude_oauth_tokens", return_value=({}, fresh_oauth, Path("/tmp/.credentials.json"))),
            mock.patch.object(common, "refresh_claude_oauth_tokens") as refresh,
            mock.patch.object(common, "run_command") as run_command,
        ):
            self.assertTrue(common.claude_auth_ready("claude", env=env))

        refresh.assert_not_called()
        run_command.assert_not_called()
        self.assertEqual(env["CLAUDE_CODE_OAUTH_TOKEN"], "sk-ant-oat01-new")

    def test_claude_auth_ready_accepts_distinct_long_lived_env_token_when_oauth_expired(self) -> None:
        env = {"HOME": "/tmp/test-home", "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-long-lived"}
        expired_oauth = {
            "accessToken": "sk-ant-oat01-expired",
            "refreshToken": "old-refresh",
            "expiresAt": 1,
            "scopes": ["user:profile"],
        }
        with (
            mock.patch.object(common, "load_claude_oauth_tokens", return_value=({}, expired_oauth, Path("/tmp/.credentials.json"))),
            mock.patch.object(common, "refresh_claude_oauth_tokens") as refresh,
            mock.patch.object(common, "run_command") as run_command,
        ):
            self.assertTrue(common.claude_auth_ready("claude", env=env))

        refresh.assert_not_called()
        run_command.assert_not_called()
        self.assertEqual(env["CLAUDE_CODE_OAUTH_TOKEN"], "sk-ant-oat01-long-lived")

    def test_claude_auth_ready_refreshes_expired_oauth(self) -> None:
        env = {"HOME": "/tmp/test-home"}
        status = mock.Mock(returncode=0, stdout=json.dumps({"loggedIn": True}))
        expired_oauth = {
            "accessToken": "old-access",
            "refreshToken": "old-refresh",
            "expiresAt": 1,
            "scopes": ["user:profile"],
        }
        refreshed_oauth = {
            "accessToken": "new-access",
            "refreshToken": "new-refresh",
            "expiresAt": int(common.time.time() * 1000) + 3_600_000,
            "scopes": ["user:profile", "user:inference"],
        }
        with (
            mock.patch.object(common, "run_command", return_value=status),
            mock.patch.object(common, "load_claude_oauth_tokens", return_value=({}, expired_oauth, Path("/tmp/.credentials.json"))),
            mock.patch.object(common, "refresh_claude_oauth_tokens", return_value=refreshed_oauth) as refresh,
        ):
            self.assertTrue(common.claude_auth_ready("claude", env=env))
        refresh.assert_called_once_with(env, account_lock_key=None, cli_binary="claude")

    def test_claude_auth_ready_fails_when_refresh_of_expired_oauth_fails(self) -> None:
        status = mock.Mock(returncode=0, stdout=json.dumps({"loggedIn": True}))
        expired_oauth = {
            "accessToken": "old-access",
            "refreshToken": "old-refresh",
            "expiresAt": 1,
        }
        with (
            mock.patch.object(common, "run_command", return_value=status),
            mock.patch.object(common, "load_claude_oauth_tokens", return_value=({}, expired_oauth, Path("/tmp/.credentials.json"))),
            mock.patch.object(common, "refresh_claude_oauth_tokens", return_value=None),
        ):
            self.assertFalse(common.claude_auth_ready("claude"))

    def test_refresh_claude_oauth_tokens_updates_credentials_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            credentials_path = Path(tmpdir) / ".claude" / ".credentials.json"
            credentials_path.parent.mkdir(parents=True)
            credentials_path.write_text(
                json.dumps(
                    {
                        "claudeAiOauth": {
                            "accessToken": "old-access",
                            "refreshToken": "old-refresh",
                            "expiresAt": 1,
                            "scopes": ["user:profile"],
                        }
                    }
                ),
                encoding="utf-8",
            )

            class _Response:
                def __enter__(self):
                    return self

                def __exit__(self, exc_type, exc, tb):
                    return False

                def read(self):
                    return json.dumps(
                        {
                            "access_token": "new-access",
                            "refresh_token": "new-refresh",
                            "expires_in": 3600,
                            "scope": "user:profile user:inference",
                        }
                    ).encode("utf-8")

            with mock.patch.object(common.urllib.request, "urlopen", return_value=_Response()):
                refreshed = common.refresh_claude_oauth_tokens({"HOME": tmpdir})

            self.assertIsNotNone(refreshed)
            stored = json.loads(credentials_path.read_text(encoding="utf-8"))
            self.assertEqual(stored["claudeAiOauth"]["accessToken"], "new-access")
            self.assertEqual(stored["claudeAiOauth"]["refreshToken"], "new-refresh")
            self.assertEqual(stored["claudeAiOauth"]["scopes"], ["user:profile", "user:inference"])

    def test_refresh_claude_oauth_tokens_returns_none_on_http_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            credentials_path = Path(tmpdir) / ".claude" / ".credentials.json"
            credentials_path.parent.mkdir(parents=True)
            credentials_path.write_text(
                json.dumps(
                    {
                        "claudeAiOauth": {
                            "accessToken": "old-access",
                            "refreshToken": "old-refresh",
                            "expiresAt": 1,
                            "scopes": ["user:profile"],
                        }
                    }
                ),
                encoding="utf-8",
            )

            with mock.patch.object(
                common.urllib.request,
                "urlopen",
                side_effect=HTTPError(common.CLAUDE_OAUTH_TOKEN_URL, 401, "bad", hdrs=None, fp=None),
            ):
                refreshed = common.refresh_claude_oauth_tokens({"HOME": tmpdir})

            self.assertIsNone(refreshed)

    def _write_expired_lane(self, tmpdir: str) -> tuple[Path, dict]:
        credentials_path = Path(tmpdir) / ".claude" / ".credentials.json"
        credentials_path.parent.mkdir(parents=True)
        payload = {
            "claudeAiOauth": {
                "accessToken": "old-access",
                "refreshToken": "old-refresh",
                "expiresAt": 1780000000000,
                "scopes": ["user:profile"],
            }
        }
        credentials_path.write_text(json.dumps(payload), encoding="utf-8")
        return credentials_path, payload

    def test_failed_refresh_leaves_credential_file_unchanged(self) -> None:
        for code in (429, 503, 400, 401):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as tmpdir:
                path, _ = self._write_expired_lane(tmpdir)
                before = path.read_bytes()
                with mock.patch.object(
                    common.urllib.request, "urlopen",
                    side_effect=HTTPError(common.CLAUDE_OAUTH_TOKEN_URL, code, "x", hdrs=None, fp=None),
                ):
                    if code in (429, 503):
                        with self.assertRaises(common.ClaudeAuthRetry):
                            common.refresh_claude_oauth_tokens({"HOME": tmpdir})
                    else:
                        self.assertIsNone(common.refresh_claude_oauth_tokens({"HOME": tmpdir}))
                self.assertEqual(path.read_bytes(), before)

    def test_429_recovers_lane_through_installed_cli_and_is_bounded(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path, payload = self._write_expired_lane(tmpdir)
            common._CLAUDE_CLI_REFRESH_LAST_ATTEMPT.clear()

            def fake_cli(command, **kwargs):
                self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", kwargs["env"])
                payload["claudeAiOauth"]["accessToken"] = "cli-access"
                payload["claudeAiOauth"]["expiresAt"] = int(time.time() * 1000) + 3600_000
                path.write_text(json.dumps(payload), encoding="utf-8")
                return mock.Mock(returncode=0, stdout="ok", stderr="")

            env = {"HOME": tmpdir, "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-stale"}
            with (
                mock.patch.object(
                    common.urllib.request, "urlopen",
                    side_effect=HTTPError(common.CLAUDE_OAUTH_TOKEN_URL, 429, "x", hdrs=None, fp=None),
                ),
                mock.patch.object(common, "run_command", side_effect=fake_cli) as run,
            ):
                refreshed = common.refresh_claude_oauth_tokens(env, cli_binary="/bin/claude")
                self.assertEqual(refreshed["accessToken"], "cli-access")
                self.assertTrue(common.claude_auth_ready(
                    "/bin/claude", env={"HOME": tmpdir}, auth_status_payload={"loggedIn": True}
                ))
                # Expire again: second attempt inside the interval must not respawn the CLI.
                payload["claudeAiOauth"]["expiresAt"] = 1780000000000
                path.write_text(json.dumps(payload), encoding="utf-8")
                with self.assertRaises(common.ClaudeAuthRetry):
                    common.refresh_claude_oauth_tokens(env, cli_binary="/bin/claude")
            self.assertEqual(run.call_count, 1)

    def test_cli_recovery_failure_keeps_credentials_and_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path, _ = self._write_expired_lane(tmpdir)
            common._CLAUDE_CLI_REFRESH_LAST_ATTEMPT.clear()
            before = path.read_bytes()
            with (
                mock.patch.object(
                    common.urllib.request, "urlopen",
                    side_effect=HTTPError(common.CLAUDE_OAUTH_TOKEN_URL, 429, "x", hdrs=None, fp=None),
                ),
                mock.patch.object(common, "run_command", return_value=mock.Mock(returncode=1)),
                self.assertRaises(common.ClaudeAuthRetry),
            ):
                common.refresh_claude_oauth_tokens({"HOME": tmpdir}, cli_binary="/bin/claude")
            self.assertEqual(path.read_bytes(), before)

    def test_direct_refresh_request_matches_installed_client_shape(self) -> None:
        self.assertEqual(set(common.CLAUDE_OAUTH_REFRESH_HEADERS), {"Content-Type", "User-Agent"})
        self.assertIn("user:plugins", common.CLAUDE_OAUTH_SCOPES)
        self.assertNotIn("org:create_api_key", common.CLAUDE_OAUTH_SCOPES)
        self.assertEqual(
            common._claude_refresh_scopes({"scopes": ["user:projects:a", "user:profile"]})[-1],
            "user:projects:a",
        )

    def test_claude_auth_ready_config_dir_lane_recovers_via_cli_on_429_and_5xx(self) -> None:
        for code in (429, 503):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as tmpdir:
                common._CLAUDE_CLI_REFRESH_LAST_ATTEMPT.clear()
                self.addCleanup(common._CLAUDE_CLI_REFRESH_LAST_ATTEMPT.clear)
                lane = Path(tmpdir) / "lane2"
                lane.mkdir()
                path = lane / ".credentials.json"
                payload = {"claudeAiOauth": {"accessToken": "old", "refreshToken": "r", "expiresAt": 1780000000000}}
                path.write_text(json.dumps(payload), encoding="utf-8")

                def fake_cli(command, **kwargs):
                    self.assertIn("--no-session-persistence", command)
                    self.assertEqual(kwargs["env"]["CLAUDE_CONFIG_DIR"], str(lane))
                    payload["claudeAiOauth"]["accessToken"] = "new"
                    payload["claudeAiOauth"]["expiresAt"] = int(time.time() * 1000) + 3600_000
                    path.write_text(json.dumps(payload), encoding="utf-8")
                    return mock.Mock(returncode=0, stdout="ok", stderr="")

                with (
                    mock.patch.object(
                        common.urllib.request, "urlopen",
                        side_effect=HTTPError(common.CLAUDE_OAUTH_TOKEN_URL, code, "x", hdrs=None, fp=None),
                    ),
                    mock.patch.object(common, "run_command", side_effect=fake_cli) as run,
                ):
                    ready = common.claude_auth_ready(
                        "/bin/claude",
                        env={"HOME": tmpdir, "CLAUDE_CONFIG_DIR": str(lane)},
                        auth_status_payload={"loggedIn": True},
                    )
                self.assertTrue(ready)
                self.assertEqual(run.call_count, 1)

    def test_temporary_oauth_failures_preserve_retry_not_auth_rejection(self) -> None:
        oauth = {"accessToken": "expired-secret", "refreshToken": "refresh-secret", "expiresAt": 1}
        for error in (
            HTTPError("https://example.invalid", 429, "secret-body", {"Retry-After": "120"}, None),
            HTTPError("https://example.invalid", 503, "secret-body", {}, None),
            common.urllib.error.URLError("secret-transport-detail"),
            TimeoutError("secret-timeout-detail"),
            json.JSONDecodeError("secret-response", "", 0),
        ):
            with (
                self.subTest(error=type(error).__name__, code=getattr(error, "code", None)),
                mock.patch.object(common, "load_claude_oauth_tokens", return_value=({}, oauth, Path("/tmp/never-written"))),
                mock.patch.object(common, "run_command", return_value=mock.Mock(returncode=0, stdout='{"loggedIn":true}')),
                mock.patch.object(common.urllib.request, "urlopen", side_effect=error),
                mock.patch.object(common, "write_json") as write,
                self.assertRaises(common.ClaudeAuthRetry) as caught,
            ):
                common.claude_auth_ready("claude", env={"HOME": "/tmp/synthetic"})
            probe = caught.exception.as_probe()
            self.assertIs(probe["ready"], False)
            self.assertEqual(probe["status"], "auth_retry_after")
            self.assertNotIn("secret", json.dumps(probe))
            self.assertEqual(bool(probe["retry_at"]), getattr(error, "code", None) == 429)
            write.assert_not_called()

    def test_auth_retry_after_uses_existing_deadline_format(self) -> None:
        future = common.datetime.now(common.timezone.utc) + common.timedelta(minutes=5)
        header = future.strftime("%a, %d %b %Y %H:%M:%S GMT")
        retry = common.ClaudeAuthRetry("safe", retry_after=header)
        self.assertEqual(retry.retry_at, future.replace(microsecond=0).isoformat().replace("+00:00", "Z"))
        now = common.datetime.now(common.timezone.utc)
        numeric = common.ClaudeAuthRetry("safe", retry_after="120")
        deadline = common.datetime.fromisoformat(numeric.retry_at.replace("Z", "+00:00"))
        self.assertGreaterEqual((deadline - now).total_seconds(), 120)
        self.assertLess((deadline - now).total_seconds(), 122)
        for header in (None, "garbage", "-1", "0", "9" * 500, "Wed, 01 Jan 2020 00:00:00 GMT"):
            with self.subTest(header=header):
                self.assertIsNone(common.ClaudeAuthRetry("safe", retry_after=header).retry_at)

    def test_invalid_oauth_success_cannot_overwrite_credentials(self) -> None:
        for body in (b"[]", b"{}", b'{"access_token":""}'):
            response = mock.MagicMock()
            response.__enter__.return_value.read.return_value = body
            with (
                self.subTest(body=body),
                mock.patch.object(common, "load_claude_oauth_tokens", return_value=({}, {"refreshToken": "secret"}, Path("/tmp/never-written"))),
                mock.patch.object(common.urllib.request, "urlopen", return_value=response),
                mock.patch.object(common, "write_json") as write,
                self.assertRaises(common.ClaudeAuthRetry),
            ):
                common.refresh_claude_oauth_tokens({"HOME": "/tmp/synthetic"})
            write.assert_not_called()

    def test_claude_oauth_refresh_lock_key_is_opaque_and_falls_back(self) -> None:
        shared = {"loggedIn": True, "organization": {"orgId": "unit-shared-org"}}
        same_shared_identity = {
            "loggedIn": True,
            "organization": {"orgId": "UNIT-SHARED-ORG"},
        }
        other = {"loggedIn": True, "organization": {"orgId": "unit-other-org"}}
        email = {"loggedIn": True, "user": {"email": "Worker@Example.test"}}
        same_email = {"loggedIn": True, "email": "worker@example.test"}

        key = common.claude_oauth_refresh_lock_key(shared, fallback="claude1")
        email_key = common.claude_oauth_refresh_lock_key(email, fallback="claude1")

        self.assertEqual(key, common.claude_oauth_refresh_lock_key(same_shared_identity, fallback="claude2"))
        self.assertNotEqual(key, common.claude_oauth_refresh_lock_key(other, fallback="claude2"))
        self.assertEqual(email_key, common.claude_oauth_refresh_lock_key(same_email, fallback="claude2"))
        self.assertRegex(key or "", r"^claude-oauth-[0-9a-f]{32}$")
        self.assertRegex(email_key or "", r"^claude-oauth-[0-9a-f]{32}$")
        self.assertNotIn("unit-shared-org", key or "")
        self.assertNotIn("worker@example.test", email_key or "")
        self.assertEqual(
            common.claude_oauth_refresh_lock_key({"loggedIn": False}, fallback="claude2"),
            "claude2",
        )

    def test_claude_auth_serializes_shared_identity_with_separate_account_fallbacks(self) -> None:
        probe = _SerializationProbe()
        shared_org = f"unit-shared-{uuid.uuid4()}"
        status_payloads = (
            {"loggedIn": True, "organization": {"orgId": shared_org}},
            {"loggedIn": True, "organization": {"orgId": shared_org}},
        )
        start = threading.Barrier(2)

        def make_credentials(config_dir: str) -> None:
            path = Path(config_dir) / ".credentials.json"
            path.write_text(
                json.dumps(
                    {
                        "claudeAiOauth": {
                            "accessToken": "old-access",
                            "refreshToken": "old-refresh",
                            "expiresAt": 1,
                            "scopes": ["user:profile"],
                        }
                    }
                ),
                encoding="utf-8",
            )

        with tempfile.TemporaryDirectory() as tmpdir_a, tempfile.TemporaryDirectory() as tmpdir_b:
            make_credentials(tmpdir_a)
            make_credentials(tmpdir_b)
            results: list[bool] = [False, False]

            def worker(
                index: int, config_dir: str, fallback: str, status_payload: dict[str, object]
            ) -> None:
                start.wait(timeout=5)
                results[index] = common.claude_auth_ready(
                    "claude",
                    env={"CLAUDE_CONFIG_DIR": config_dir},
                    account_lock_key=fallback,
                    auth_status_payload=status_payload,
                )

            with mock.patch.object(common.urllib.request, "urlopen", side_effect=probe):
                threads = [
                    threading.Thread(target=worker, args=(0, tmpdir_a, "claude1", status_payloads[0])),
                    threading.Thread(target=worker, args=(1, tmpdir_b, "claude2", status_payloads[1])),
                ]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=5)

        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertTrue(all(results))
        self.assertEqual(probe.calls, 2)
        self.assertEqual(probe.max_active, 1, "refresh calls overlapped")

    def test_claude_auth_derives_identity_lock_from_live_status(self) -> None:
        status = mock.Mock(
            returncode=0,
            stdout=json.dumps({"loggedIn": True, "orgId": "unit-live-org"}),
        )
        expired_oauth = {
            "accessToken": "old-access",
            "refreshToken": "old-refresh",
            "expiresAt": 1,
        }
        refreshed_oauth = {
            "accessToken": "new-access",
            "refreshToken": "new-refresh",
            "expiresAt": int(common.time.time() * 1000) + 3_600_000,
        }
        with (
            mock.patch.object(common, "run_command", return_value=status),
            mock.patch.object(
                common,
                "load_claude_oauth_tokens",
                return_value=({}, expired_oauth, Path("/tmp/.credentials.json")),
            ),
            mock.patch.object(
                common, "refresh_claude_oauth_tokens", return_value=refreshed_oauth
            ) as refresh,
        ):
            self.assertTrue(
                common.claude_auth_ready(
                    "claude", env={"HOME": "/tmp/test-home"}, account_lock_key="claude2"
                )
            )

        self.assertEqual(
            refresh.call_args.kwargs["account_lock_key"],
            common.claude_oauth_refresh_lock_key(
                {"loggedIn": True, "orgId": "unit-live-org"}, fallback="claude2"
            ),
        )

    def test_refresh_claude_oauth_tokens_serializes_same_account_lock_key(self) -> None:
        # Two distinct CLI identities (separate credentials files) that share
        # one Anthropic account must never have their refresh network calls
        # overlap in time, since concurrent refreshes against a shared
        # account have been observed to trip rate limiting.
        probe = _SerializationProbe()

        def make_credentials(tmpdir: str) -> None:
            path = Path(tmpdir) / ".claude" / ".credentials.json"
            path.parent.mkdir(parents=True)
            path.write_text(
                json.dumps(
                    {
                        "claudeAiOauth": {
                            "accessToken": "old-access",
                            "refreshToken": "old-refresh",
                            "expiresAt": 1,
                            "scopes": ["user:profile"],
                        }
                    }
                ),
                encoding="utf-8",
            )

        with tempfile.TemporaryDirectory() as tmpdir_a, tempfile.TemporaryDirectory() as tmpdir_b:
            make_credentials(tmpdir_a)
            make_credentials(tmpdir_b)
            lock_key = f"test-shared-account-{uuid.uuid4()}"
            results: list[dict | None] = [None, None]

            def worker(index: int, home: str) -> None:
                results[index] = common.refresh_claude_oauth_tokens(
                    {"HOME": home}, account_lock_key=lock_key
                )

            with mock.patch.object(common.urllib.request, "urlopen", side_effect=probe):
                threads = [
                    threading.Thread(target=worker, args=(0, tmpdir_a)),
                    threading.Thread(target=worker, args=(1, tmpdir_b)),
                ]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=5)

            self.assertTrue(all(results))
            self.assertEqual(probe.calls, 2)
            self.assertEqual(probe.max_active, 1, "refresh calls overlapped")

    def test_refresh_claude_oauth_tokens_without_lock_key_is_unserialized(self) -> None:
        # account_lock_key is optional and defaults to no locking, matching
        # every existing caller that predates this parameter.
        with tempfile.TemporaryDirectory() as tmpdir:
            credentials_path = Path(tmpdir) / ".claude" / ".credentials.json"
            credentials_path.parent.mkdir(parents=True)
            credentials_path.write_text(
                json.dumps(
                    {
                        "claudeAiOauth": {
                            "accessToken": "old-access",
                            "refreshToken": "old-refresh",
                            "expiresAt": 1,
                            "scopes": ["user:profile"],
                        }
                    }
                ),
                encoding="utf-8",
            )

            class _Response:
                def __enter__(self):
                    return self

                def __exit__(self, exc_type, exc, tb):
                    return False

                def read(self):
                    return json.dumps(
                        {"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 3600}
                    ).encode("utf-8")

            with mock.patch.object(common.urllib.request, "urlopen", return_value=_Response()):
                refreshed = common.refresh_claude_oauth_tokens({"HOME": tmpdir})

            self.assertIsNotNone(refreshed)
            self.assertEqual(refreshed["accessToken"], "new-access")


class StableCanonicalLockPathTests(unittest.TestCase):
    def test_data_leaf_symlinks_are_rejected_before_lock_acquisition(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            target_dir = root / "target"
            target_dir.mkdir()
            cases = (
                (
                    common.canonical_task_state_lock_path,
                    root / "ai-status.json",
                    target_dir / "ai-status.json",
                    "task-state",
                ),
                (
                    common.activity_audit_lock_path,
                    root / "ai-activity-log.jsonl",
                    target_dir / "ai-activity-log.jsonl",
                    "activity-audit",
                ),
            )
            for lock_path_for, data_path, target, plane in cases:
                with self.subTest(plane=plane):
                    target.write_text("{}\n", encoding="utf-8")
                    data_path.symlink_to(target)
                    with self.assertRaisesRegex(
                        RuntimeError,
                        rf"canonical {plane} data path contains a symlink",
                    ):
                        lock_path_for(data_path)

    def test_lock_paths_reject_parent_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            real_root = root / "real-status-root"
            real_root.mkdir()
            alias_root = root / "status-root-alias"
            alias_root.symlink_to(real_root, target_is_directory=True)

            for lock_path_for, leaf in (
                (common.canonical_task_state_lock_path, "ai-status.json"),
                (common.activity_audit_lock_path, "ai-activity-log.jsonl"),
            ):
                with self.assertRaisesRegex(
                    RuntimeError,
                    "path contains a symlink",
                ):
                    lock_path_for(alias_root / leaf)

    def test_stable_sidecar_rejects_a_symlink_leaf(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            target = root / "foreign.lock"
            target.touch()
            sidecar = root / "task-state.lock"
            sidecar.symlink_to(target)

            with self.assertRaisesRegex(
                RuntimeError,
                "stable lock sidecar cannot be a symlink",
            ):
                with common.stable_sidecar_lock(
                    sidecar,
                    plane="task_state",
                    shared=False,
                    nonblocking=False,
                ):
                    self.fail("symlinked sidecar must never be acquired")

    def test_stable_sidecar_resolves_a_parent_alias_and_creates_regular_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            real_root = root / "real-root"
            real_root.mkdir()
            alias_root = root / "root-alias"
            alias_root.symlink_to(real_root, target_is_directory=True)
            requested = alias_root / "activity-audit.lock"
            expected = real_root / "activity-audit.lock"

            with common.stable_sidecar_lock(
                requested,
                plane="activity_audit",
                shared=False,
                nonblocking=False,
            ):
                self.assertTrue(expected.is_file())
                self.assertFalse(expected.is_symlink())

    def test_stable_sidecar_rejects_path_swap_after_flock(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            lock_path = root / "task-state.lock"
            replacement = root / "replacement.lock"
            replacement.touch()
            real_flock = common.fcntl.flock

            def swap_after_flock(descriptor: int, operation: int) -> None:
                real_flock(descriptor, operation)
                os.replace(replacement, lock_path)

            with (
                mock.patch.object(common.fcntl, "flock", side_effect=swap_after_flock),
                self.assertRaisesRegex(
                    RuntimeError,
                    "stable lock sidecar changed while opening",
                ),
            ):
                with common.stable_sidecar_lock(
                    lock_path,
                    plane="task_state",
                    shared=False,
                    nonblocking=False,
                ):
                    self.fail("replaced sidecar pathname must never be admitted")

    def test_stable_sidecar_identity_validation_eagain_is_propagated(self) -> None:
        """Verify that an EAGAIN OSError raised from the post-flock identity validation
        is propagated and NOT converted to LockContentionError."""
        import errno
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            lock_path = root / "task-state.lock"

            call_count = 0
            def fake_assert(*args, **kwargs):
                nonlocal call_count
                call_count += 1
                if call_count > 1:
                    raise OSError(errno.EAGAIN, "EAGAIN during validation")

            mock_flock = mock.Mock(side_effect=common.fcntl.flock)

            with (
                mock.patch("common._assert_stable_lock_identity", fake_assert),
                mock.patch.object(common.fcntl, "flock", mock_flock),
                self.assertRaises(OSError) as ctx,
            ):
                with common.stable_sidecar_lock(
                    lock_path,
                    plane="task_state",
                    shared=False,
                    nonblocking=True,
                ):
                    self.fail("should not reach here")
            self.assertEqual(ctx.exception.errno, errno.EAGAIN)
            self.assertNotIsInstance(ctx.exception, common.LockContentionError)
            mock_flock.assert_called()

    def test_pid_change_resets_inherited_thread_local_state(self) -> None:
        fake_handle = mock.Mock()
        common._STABLE_LOCK_LOCAL.held = {
            "inherited": {
                "handle": fake_handle,
                "depth": 1,
                "rank": 1,
                "plane": "runtime_admission",
                "shared": False,
            }
        }
        common._STABLE_LOCK_LOCAL.stack = ["inherited"]
        common._STABLE_LOCK_LOCAL.pid = 100
        try:
            with mock.patch.object(common.os, "getpid", return_value=200):
                held, stack = common._stable_lock_state()
            fake_handle.close.assert_called_once_with()
            self.assertEqual(held, {})
            self.assertEqual(stack, [])
            self.assertEqual(common._STABLE_LOCK_LOCAL.pid, 200)
        finally:
            common._STABLE_LOCK_LOCAL.held = {}
            common._STABLE_LOCK_LOCAL.stack = []
            common._STABLE_LOCK_LOCAL.pid = os.getpid()

    def test_forked_child_does_not_reenter_inherited_thread_local_lock(self) -> None:
        context = multiprocessing.get_context("fork")
        with tempfile.TemporaryDirectory() as tmpdir:
            lock_path = Path(tmpdir) / "task-state.lock"
            parent_connection, child_connection = context.Pipe(duplex=False)
            with common.stable_sidecar_lock(
                lock_path,
                plane="task_state",
                shared=False,
                nonblocking=False,
            ):
                process = context.Process(
                    target=_probe_forked_stable_lock,
                    args=(str(lock_path), child_connection),
                )
                process.start()
                child_connection.close()
                self.assertTrue(
                    parent_connection.poll(5),
                    "forked lock probe did not return",
                )
                self.assertEqual(parent_connection.recv(), "blocked")
                process.join(timeout=5)
                if process.is_alive():
                    process.kill()
                    process.join(timeout=5)
                    self.fail("forked lock probe hung")
                self.assertEqual(process.exitcode, 0)
            parent_connection.close()


class ActivityAuditRecoveryTests(unittest.TestCase):
    def _leave_pending_rotation(self, log_path: Path) -> dict:
        context = multiprocessing.get_context("fork")
        process = context.Process(
            target=_sigkill_during_activity_rotation,
            args=(str(log_path), "intent"),
        )
        process.start()
        process.join(timeout=10)
        if process.is_alive():
            process.kill()
            process.join(timeout=5)
            self.fail("rotation child hung while creating pending intent")
        self.assertEqual(process.exitcode, -9)
        intent_path = common.activity_rotation_intent_path(log_path)
        self.assertTrue(intent_path.exists())
        return json.loads(intent_path.read_text(encoding="utf-8"))

    def _audit_rows(self, log_path: Path) -> list[dict]:
        rows: list[dict] = []
        with common.activity_audit_lock_file(
            log_path,
            shared=True,
            nonblocking=False,
        ):
            for source in common.activity_audit_source_paths_unlocked(log_path):
                if source.suffix == ".gz":
                    with gzip.open(source, "rt", encoding="utf-8") as handle:
                        text = handle.read()
                else:
                    text = source.read_text(encoding="utf-8")
                for line in text.splitlines():
                    if not line:
                        continue
                    row = json.loads(line)
                    if common._is_activity_lineage_head(row):
                        continue
                    rows.append(row)
        return rows

    def test_sigkill_at_each_rotation_boundary_recovers_exactly_once(self) -> None:
        context = multiprocessing.get_context("fork")
        for point in (
            "stage_archive",
            "stage_tail",
            "intent",
            "archive",
            "tail",
            "lineage",
        ):
            with self.subTest(point=point), tempfile.TemporaryDirectory() as tmpdir:
                log_path = Path(tmpdir) / "ai-activity-log.jsonl"
                original = [
                    {
                        "event_id": f"original-{index}",
                        "payload": "x" * 256,
                    }
                    for index in range(3)
                ]
                log_path.write_text(
                    "".join(json.dumps(row) + "\n" for row in original),
                    encoding="utf-8",
                )
                process = context.Process(
                    target=_sigkill_during_activity_rotation,
                    args=(str(log_path), point),
                )
                process.start()
                process.join(timeout=10)
                if process.is_alive():
                    process.kill()
                    process.join(timeout=5)
                    self.fail(f"rotation child hung at {point}")
                self.assertEqual(process.exitcode, -9)

                common.write_activity_log(
                    {
                        "paths": {
                            "activity_log": str(log_path),
                            "activity_log_rotate_bytes": 1,
                        }
                    },
                    {
                        "event_id": "restart-event",
                        "type": "rotation_test",
                    },
                )

                rows = self._audit_rows(log_path)
                counts: dict[str, int] = {}
                for row in rows:
                    event_id = str(row.get("event_id") or "")
                    counts[event_id] = counts.get(event_id, 0) + 1
                self.assertEqual(
                    counts,
                    {
                        "original-0": 1,
                        "original-1": 1,
                        "original-2": 1,
                        "restart-event": 1,
                    },
                )
                self.assertFalse(
                    common.activity_rotation_intent_path(log_path).exists()
                )

    def test_rotation_recovery_rejects_symlinked_intent_and_stage_leaves(self) -> None:
        for target in ("intent", "archive_stage", "tail_stage"):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as tmpdir:
                log_path = Path(tmpdir) / "ai-activity-log.jsonl"
                log_path.write_text(
                    "".join(
                        json.dumps(
                            {
                                "event_id": f"original-{index}",
                                "payload": "x" * 256,
                            }
                        )
                        + "\n"
                        for index in range(3)
                    ),
                    encoding="utf-8",
                )
                intent = self._leave_pending_rotation(log_path)
                transaction_id = str(intent["transaction_id"])
                stage_archive, stage_tail = common._activity_rotation_stage_paths(
                    log_path,
                    transaction_id,
                )
                target_path = {
                    "intent": common.activity_rotation_intent_path(log_path),
                    "archive_stage": stage_archive,
                    "tail_stage": stage_tail,
                }[target]
                external = Path(tmpdir) / f"external-{target}"
                external.write_bytes(target_path.read_bytes())
                target_path.unlink()
                target_path.symlink_to(external)

                with self.assertRaisesRegex(
                    RuntimeError,
                    "stable regular file|path contains a symlink",
                ):
                    common.write_activity_log(
                        {
                            "paths": {
                                "activity_log": str(log_path),
                                "activity_log_rotate_bytes": 1_000_000,
                            }
                        },
                        {
                            "event_id": "must-not-append",
                            "type": "rotation_test",
                        },
                    )

    def test_rotation_guard_rejects_append_behind_pending_intent(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            log_path = Path(tmpdir) / "ai-activity-log.jsonl"
            log_path.write_text(
                "".join(
                    json.dumps(
                        {
                            "event_id": f"original-{index}",
                            "payload": "x" * 256,
                        }
                    )
                    + "\n"
                    for index in range(3)
                ),
                encoding="utf-8",
            )
            intent = self._leave_pending_rotation(log_path)
            intent_path = common.activity_rotation_intent_path(log_path)
            original_log = log_path.read_bytes()
            original_intent = intent_path.read_bytes()

            with (
                mock.patch.dict(
                    os.environ,
                    {common.ACTIVITY_ROTATION_WRITER_GUARD_ENV: "1"},
                ),
                self.assertRaisesRegex(RuntimeError, "recovery is pending"),
            ):
                common.write_activity_log(
                    {
                        "paths": {
                            "activity_log": str(log_path),
                            "activity_log_rotate_bytes": 1_000_000,
                        }
                    },
                    {
                        "event_id": "must-not-append",
                        "type": "rotation_test",
                    },
                )

            self.assertEqual(log_path.read_bytes(), original_log)
            self.assertEqual(intent_path.read_bytes(), original_intent)
            self.assertEqual(
                json.loads(intent_path.read_text(encoding="utf-8")),
                intent,
            )

    def test_append_below_rotation_threshold_does_not_scan_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            log_path = Path(tmpdir) / "ai-activity-log.jsonl"
            log_path.write_text('{"event_id":"old"}\n', encoding="utf-8")

            with mock.patch.object(
                common,
                "activity_audit_source_paths_unlocked",
                side_effect=AssertionError("history must stay unopened"),
            ):
                common.write_activity_log(
                    {
                        "paths": {
                            "activity_log": str(log_path),
                            "activity_log_rotate_bytes": 1024 * 1024,
                        }
                    },
                    {"event_id": "new", "type": "bounded_append_test"},
                )

            self.assertEqual(
                [row["event_id"] for row in self._audit_rows(log_path)],
                ["old", "new"],
            )

    def test_append_above_rotation_threshold_still_scans_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            log_path = Path(tmpdir) / "ai-activity-log.jsonl"
            log_path.write_text(
                json.dumps({"event_id": "old", "payload": "x" * 256}) + "\n",
                encoding="utf-8",
            )

            with (
                mock.patch.object(
                    common,
                    "activity_audit_source_paths_unlocked",
                    side_effect=RuntimeError("history validation marker"),
                ),
                self.assertRaisesRegex(RuntimeError, "history validation marker"),
            ):
                common.write_activity_log(
                    {
                        "paths": {
                            "activity_log": str(log_path),
                            "activity_log_rotate_bytes": 1,
                        }
                    },
                    {"event_id": "must-not-append", "type": "rotation_test"},
                )

            self.assertNotIn("must-not-append", log_path.read_text(encoding="utf-8"))

    def test_interrupted_non_newline_tail_is_repaired_before_append(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            log_path = Path(tmpdir) / "ai-activity-log.jsonl"
            log_path.write_bytes(
                b'{"event_id":"old"}\n{"event_id":"partial"'
            )

            common.write_activity_log(
                {
                    "paths": {
                        "activity_log": str(log_path),
                        "activity_log_rotate_bytes": 1024 * 1024,
                    }
                },
                {"event_id": "new", "type": "tail_recovery_test"},
            )

            rows = self._audit_rows(log_path)
            self.assertEqual(
                [row["event_id"] for row in rows],
                ["old", "new"],
            )

    def test_complete_json_without_newline_is_preserved_before_append(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            log_path = Path(tmpdir) / "ai-activity-log.jsonl"
            log_path.write_bytes(b'{"event_id":"old"}')

            common.write_activity_log(
                {
                    "paths": {
                        "activity_log": str(log_path),
                        "activity_log_rotate_bytes": 1024 * 1024,
                    }
                },
                {"event_id": "new", "type": "tail_recovery_test"},
            )

            rows = self._audit_rows(log_path)
            self.assertEqual(
                [row["event_id"] for row in rows],
                ["old", "new"],
            )

    def test_symlinked_rotated_archive_source_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            log_path = Path(tmpdir) / "ai-activity-log.jsonl"
            log_path.write_text('{"event_id":"active"}\n', encoding="utf-8")
            archive_dir = log_path.parent / "archive" / "logs"
            archive_dir.mkdir(parents=True)
            external = Path(tmpdir) / "external-payload.gz"
            with gzip.open(external, "wt", encoding="utf-8") as handle:
                handle.write('{"event_id":"forged"}\n')
            archive_leaf = archive_dir / f"{log_path.name}-deadbeef.gz"
            archive_leaf.symlink_to(external)

            with self.assertRaisesRegex(
                RuntimeError,
                "path contains a symlink|source leaf cannot be a symlink",
            ):
                with common.activity_audit_lock_file(
                    log_path, shared=True, nonblocking=False
                ):
                    common.activity_audit_source_paths_unlocked(log_path)


class LogicalActivityReaderTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.log_path = self.root / "ai-activity-log.jsonl"
        self.archive_dir = self.root / "archive" / "logs"
        self.archive_dir.mkdir(parents=True, exist_ok=True)
        self.legacy_dir = self.root / ".orchestrator" / "logs" / "activity-log-archive"
        self.legacy_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self.temp_dir.cleanup()

    def _write_gz(self, path: Path, entries: list[dict]):
        with gzip.open(path, "wt", encoding="utf-8") as handle:
            for entry in entries:
                handle.write(json.dumps(entry) + "\n")

    def _make_entries(self, start_id: int, count: int) -> list[dict]:
        return [
            {
                "event_id": f"event-{i}",
                "ts": "2026-07-16T12:00:00Z",
                "agent": "Test",
                "message": f"entry {i}"
            }
            for i in range(start_id, start_id + count)
        ]

    def _write_active(self, entries: list[dict]) -> None:
        self.log_path.write_text(
            "".join(json.dumps(entry) + "\n" for entry in entries),
            encoding="utf-8",
        )

    def _write_registered_content_archive(
        self,
        archive_name: str | None,
        entries: list[dict],
        *,
        tail_entries: list[dict] | None = None,
    ) -> Path:
        archive_payload = b"".join(
            (json.dumps(entry) + "\n").encode("utf-8") for entry in entries
        )
        payload_sha256 = hashlib.sha256(archive_payload).hexdigest()
        archive_name = archive_name or (
            f"{self.log_path.name}-{payload_sha256}.gz"
        )
        archive_path = self.archive_dir / archive_name
        self._write_gz(archive_path, entries)
        tail_payload = b"".join(
            (json.dumps(entry) + "\n").encode("utf-8")
            for entry in (tail_entries or [])
        )
        transaction_id = "activity-rotation-test-nonadjacent-tail"
        row = {
            "record_type": common.ACTIVITY_ROTATION_LINEAGE_RECORD_TYPE,
            "schema_version": common.ACTIVITY_LOG_ROTATION_SCHEMA_VERSION,
            "log_name": self.log_path.name,
            "sequence": 1,
            "transaction_id": transaction_id,
            "archive_relative_path": str(archive_path.relative_to(self.root)),
            "archive_payload_sha256": payload_sha256,
            "archive_gzip_sha256": hashlib.sha256(
                archive_path.read_bytes()
            ).hexdigest(),
            "archive_byte_count": len(archive_payload),
            "archive_line_count": len(entries),
            "source_sha256": payload_sha256,
            "source_payload_sha256": payload_sha256,
            "source_byte_count": len(archive_payload),
            "source_line_count": len(entries),
            "tail_sha256": hashlib.sha256(tail_payload).hexdigest(),
            "tail_byte_count": len(tail_payload),
            "tail_line_count": len(tail_payload.splitlines()) if tail_payload else 0,
            "previous_sequence": 0,
            "previous_transaction_id": None,
            "previous_lineage_sha256": hashlib.sha256(b"").hexdigest(),
            "boundary_normalization": None,
        }
        lineage_bytes = common._canonical_json_line(row)
        lineage_path = common.activity_rotation_lineage_path(self.log_path)
        lineage_path.parent.mkdir(parents=True, exist_ok=True)
        lineage_path.write_bytes(lineage_bytes)
        control = {
            "record_type": common.ACTIVITY_ROTATION_HEAD_RECORD_TYPE,
            "schema_version": common.ACTIVITY_LOG_ROTATION_SCHEMA_VERSION,
            "log_name": self.log_path.name,
            "sequence": row["sequence"],
            "transaction_id": transaction_id,
            "archive_payload_sha256": row["archive_payload_sha256"],
            "archive_gzip_sha256": row["archive_gzip_sha256"],
            "lineage_sha256": hashlib.sha256(lineage_bytes).hexdigest(),
            "lineage_row_sha256": common._canonical_json_sha256(row),
            "tail_sha256": row["tail_sha256"],
            "tail_byte_count": row["tail_byte_count"],
            "tail_line_count": row["tail_line_count"],
        }
        self.log_path.write_bytes(common._canonical_json_line(control) + tail_payload)
        return archive_path

    def _append_active(self, entries: list[dict]) -> None:
        with self.log_path.open("ab") as handle:
            for entry in entries:
                handle.write((json.dumps(entry) + "\n").encode("utf-8"))

    def _lineage_rows(self) -> list[dict]:
        lineage_path = common.activity_rotation_lineage_path(self.log_path)
        return [
            json.loads(line)
            for line in lineage_path.read_text(encoding="utf-8").splitlines()
            if line
        ]

    def _write_lineage_rows(self, rows: list[dict]) -> None:
        common.activity_rotation_lineage_path(self.log_path).write_text(
            "".join(common._canonical_json_line(row).decode("utf-8") for row in rows),
            encoding="utf-8",
        )

    def _append_and_rotate(
        self,
        entries: list[dict],
        *,
        keep_lines: int = 0,
    ) -> Path:
        if self.log_path.exists():
            self._append_active(entries)
        else:
            self._write_active(entries)
        with common.activity_audit_lock_file(self.log_path, shared=False):
            archive = common.rotate_activity_log_unlocked(
                self.log_path,
                max_bytes=1,
                keep_lines=keep_lines,
            )
        assert archive is not None
        return archive

    def _two_content_rotations(self, *, keep_lines: int = 0) -> tuple[Path, Path, bytes]:
        line_count = max(1, keep_lines + 1)
        first = self._append_and_rotate(
            [
                {"event_id": f"content-0-{index}", "message": "first"}
                for index in range(line_count)
            ],
            keep_lines=keep_lines,
        )
        first_control = self.log_path.read_bytes().splitlines(keepends=True)[0]
        second = self._append_and_rotate(
            [
                {"event_id": f"content-1-{index}", "message": "second"}
                for index in range(line_count)
            ],
            keep_lines=keep_lines,
        )
        return first, second, first_control

    def test_exact_1000_line_overlap_two_archives_and_callback(self):
        entries1 = self._make_entries(0, 1500)
        entries2 = self._make_entries(500, 1500)

        f1 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T0358Z.gz"
        f2 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T1130Z.gz"
        self._write_gz(f1, entries1)
        self._write_gz(f2, entries2)

        collapsed_info = []
        def on_collapse(prev_p, next_p, lines, bytes_count, digest):
            collapsed_info.append({
                "prev_source": str(prev_p),
                "next_source": str(next_p),
                "lines": lines,
                "bytes": bytes_count,
                "digest": digest
            })

        results = list(common.stream_logical_activity(self.log_path, on_collapse=on_collapse))
        self.assertEqual(len(results), 2000)
        for idx, (entry, _, _) in enumerate(results):
            self.assertEqual(entry["event_id"], f"event-{idx}")

        self.assertEqual(len(collapsed_info), 1)
        self.assertEqual(collapsed_info[0]["prev_source"], str(f1))
        self.assertEqual(collapsed_info[0]["next_source"], str(f2))

    def test_unregistered_999_line_overlap_is_rejected(self):
        entries1 = self._make_entries(0, 1500)
        entries2 = self._make_entries(501, 1500)
        f1 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T0358Z.gz"
        f2 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T1130Z.gz"
        self._write_gz(f1, entries1)
        self._write_gz(f2, entries2)

        with self.assertRaisesRegex(RuntimeError, "Invalid overlap length 999"):
            list(common.stream_logical_activity(self.log_path))

    def test_three_consecutive_legacy_overlaps(self):
        entries1 = self._make_entries(0, 1500)
        entries2 = self._make_entries(500, 2000)
        entries3 = self._make_entries(1500, 1500)

        f1 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T0358Z.gz"
        f2 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T1130Z.gz"
        f3 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T1301Z.gz"
        self._write_gz(f1, entries1)
        self._write_gz(f2, entries2)
        self._write_gz(f3, entries3)

        results = list(common.stream_logical_activity(self.log_path))
        self.assertEqual(len(results), 3000)
        for idx, (entry, _, _) in enumerate(results):
            self.assertEqual(entry["event_id"], f"event-{idx}")

    def test_legacy_archive_to_active_log_overlap(self):
        entries1 = self._make_entries(500, 1000)
        entries_active = self._make_entries(500, 1500)

        f1 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T1450Z.gz"
        self._write_gz(f1, entries1)
        self.log_path.write_text("".join(json.dumps(e) + "\n" for e in entries_active), encoding="utf-8")

        results = list(common.stream_logical_activity(self.log_path))
        self.assertEqual(len(results), 1500)
        for idx, (entry, _, _) in enumerate(results):
            self.assertEqual(entry["event_id"], f"event-{500 + idx}")

    def test_first_content_rotation_excludes_verified_legacy_active_prefix(self):
        legacy_entries = self._make_entries(0, 1500)
        active_entries = self._make_entries(500, 1800)
        predecessor = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T1450Z.gz"
        self._write_gz(predecessor, legacy_entries)
        self._write_active(active_entries)

        with common.activity_audit_lock_file(self.log_path, shared=False):
            archive = common.rotate_activity_log_unlocked(
                self.log_path,
                max_bytes=1,
                keep_lines=1000,
            )

        self.assertIsNotNone(archive)
        with gzip.open(archive, "rt", encoding="utf-8") as handle:
            archived_ids = [
                json.loads(line)["event_id"]
                for line in handle.read().splitlines()
                if line
            ]
        self.assertEqual(archived_ids[0], "event-1500")
        self.assertNotIn("event-500", archived_ids)

        rows = self._lineage_rows()
        self.assertEqual(len(rows), 1)
        boundary = rows[0]["boundary_normalization"]
        self.assertEqual(boundary["excluded_prefix_line_count"], 1000)
        self.assertEqual(boundary["predecessor_relative_path"], str(predecessor.relative_to(self.root)))

        logical_ids = [entry["event_id"] for entry, _, _ in common.stream_logical_activity(self.log_path)]
        self.assertEqual(logical_ids, [f"event-{idx}" for idx in range(2300)])

    def test_boundary_predecessor_replacement_cannot_hide_excluded_rows(self):
        legacy_entries = self._make_entries(0, 1500)
        active_entries = self._make_entries(500, 1800)
        predecessor = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T1450Z.gz"
        self._write_gz(predecessor, legacy_entries)
        self._write_active(active_entries)

        with common.activity_audit_lock_file(self.log_path, shared=False):
            common.rotate_activity_log_unlocked(
                self.log_path,
                max_bytes=1,
                keep_lines=1000,
            )

        # Replace the pinned predecessor with a valid gzip that contains only
        # its non-overlap prefix. Trusting the manifest without reopening this
        # source would silently lose the 1000 excluded rows.
        self._write_gz(predecessor, legacy_entries[:500])
        with self.assertRaises(common.ActivityAuditInvariantError) as ctx:
            list(common.stream_logical_activity(self.log_path))

        self.assertEqual(
            ctx.exception.diagnostic["invariant"],
            "activity_content_identity",
        )
        self.assertIn(
            "boundary predecessor identity mismatch",
            ctx.exception.diagnostic["message"],
        )

    def test_first_content_rotation_rejects_bad_boundary_candidates(self):
        predecessor = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T1450Z.gz"
        legacy_entries = self._make_entries(0, 1500)
        self._write_gz(predecessor, legacy_entries)

        bad_cases = {
            "999": self._make_entries(501, 1200),
            "1001": self._make_entries(499, 1200),
            "mismatch": [
                *self._make_entries(500, 999),
                {"event_id": "event-1499", "message": "mutated"},
                *self._make_entries(1500, 200),
            ],
        }
        for name, active_entries in bad_cases.items():
            with self.subTest(name=name):
                self._write_active(active_entries)
                with self.assertRaisesRegex(
                    RuntimeError,
                    "invalid first content-addressed boundary",
                ):
                    with common.activity_audit_lock_file(self.log_path, shared=False):
                        common.rotate_activity_log_unlocked(
                            self.log_path,
                            max_bytes=1,
                            keep_lines=1000,
                        )
                self.assertFalse(common.activity_rotation_lineage_path(self.log_path).exists())
                content_archives = [
                    path
                    for path in self.archive_dir.glob("ai-activity-log.jsonl-*.gz")
                    if common.classify_source(path) == "content_addressed"
                ]
                self.assertEqual(content_archives, [])

    def test_content_lineage_order_overrides_hash_lexical_order(self):
        candidates = []
        for index in range(30):
            entry = {"event_id": f"content-{index}", "message": f"payload {index}"}
            payload = (json.dumps(entry) + "\n").encode("utf-8")
            candidates.append((hashlib.sha256(payload).hexdigest(), entry))
        ordered = sorted(candidates, key=lambda item: item[0])
        creation_entries = [ordered[-1][1], ordered[0][1], ordered[len(ordered) // 2][1]]

        for entry in creation_entries:
            if self.log_path.exists():
                self._append_active([entry])
            else:
                self._write_active([entry])
            with common.activity_audit_lock_file(self.log_path, shared=False):
                common.rotate_activity_log_unlocked(
                    self.log_path,
                    max_bytes=1,
                    keep_lines=0,
                )

        rows = self._lineage_rows()
        lineage_names = [Path(row["archive_relative_path"]).name for row in rows]
        self.assertNotEqual(lineage_names, sorted(lineage_names))
        with common.activity_audit_lock_file(self.log_path, shared=True):
            source_names = [
                path.name
                for path in common.activity_audit_source_paths_unlocked(self.log_path)
                if common.classify_source(path) == "content_addressed"
            ]
        self.assertEqual(source_names, lineage_names)
        logical_ids = [entry["event_id"] for entry, _, _ in common.stream_logical_activity(self.log_path)]
        self.assertEqual(logical_ids, [entry["event_id"] for entry in creation_entries])

    def test_content_archive_basename_must_match_payload_digest(self):
        archive = self._write_registered_content_archive(
            f"{self.log_path.name}-{'0' * 64}.gz",
            [{"event_id": "wrong-content-name", "message": "payload"}],
        )

        with self.assertRaises(common.ActivityAuditInvariantError) as ctx:
            list(common.stream_logical_activity(self.log_path))

        self.assertEqual(
            ctx.exception.diagnostic["invariant"],
            "activity_content_identity",
        )
        self.assertEqual(
            ctx.exception.diagnostic["message"],
            "activity content-addressed archive basename digest mismatch",
        )
        self.assertTrue(archive.exists())

    def test_archive_metrics_bind_raw_and_payload_to_one_stream(self):
        first_payload = b'{"event_id":"coherent-first"}\n'
        replacement_payload = b'{"event_id":"coherent-later"}\n'
        self.assertEqual(len(first_payload), len(replacement_payload))
        first_bytes = gzip.compress(first_payload, compresslevel=0, mtime=1)
        replacement_bytes = gzip.compress(
            replacement_payload,
            compresslevel=0,
            mtime=2,
        )
        self.assertEqual(len(first_bytes), len(replacement_bytes))
        self.assertNotEqual(first_bytes, replacement_bytes)

        archive = self.archive_dir / "coherent-pass.gz"
        archive.write_bytes(first_bytes)
        original_stat = archive.stat()
        real_gzip_file = gzip.GzipFile

        def replace_before_decompression(*args, **kwargs):
            with archive.open("r+b") as handle:
                handle.write(replacement_bytes)
                handle.truncate()
            os.utime(
                archive,
                ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns),
            )
            return real_gzip_file(*args, **kwargs)

        with mock.patch.object(
            common.gzip,
            "GzipFile",
            side_effect=replace_before_decompression,
        ):
            metrics = common._stream_activity_archive_metrics(archive)

        self.assertEqual(
            metrics.gzip_sha256,
            hashlib.sha256(replacement_bytes).hexdigest(),
        )
        self.assertEqual(metrics.gzip_byte_count, len(replacement_bytes))
        self.assertEqual(
            metrics.payload_sha256,
            hashlib.sha256(replacement_payload).hexdigest(),
        )
        self.assertEqual(metrics.payload_byte_count, len(replacement_payload))
        self.assertEqual(metrics.payload_line_count, 1)

    def test_archive_metrics_close_descriptor_when_fdopen_fails(self):
        archive = self.archive_dir / "fdopen-failure.gz"
        archive.write_bytes(gzip.compress(b'{"event_id":"fdopen"}\n'))
        real_open = os.open
        opened_descriptors: list[int] = []

        def tracking_open(*args, **kwargs):
            descriptor = real_open(*args, **kwargs)
            opened_descriptors.append(descriptor)
            return descriptor

        with (
            mock.patch.object(common.os, "open", side_effect=tracking_open),
            mock.patch.object(common.os, "fdopen", side_effect=OSError("injected")),
            self.assertRaisesRegex(
                RuntimeError,
                "activity rotation archive is unreadable",
            ),
        ):
            common._stream_activity_archive_metrics(archive)

        self.assertEqual(len(opened_descriptors), 1)
        with self.assertRaises(OSError):
            os.fstat(opened_descriptors[0])

    def test_lineage_tamper_and_rollback_fail_closed(self):
        for keep_lines in (0, 2):
            with self.subTest(keep_lines=keep_lines):
                self.tearDown()
                self.setUp()
                self._write_active(self._make_entries(0, 4))
                with common.activity_audit_lock_file(self.log_path, shared=False):
                    archive = common.rotate_activity_log_unlocked(
                        self.log_path,
                        max_bytes=1,
                        keep_lines=keep_lines,
                    )
                self.assertIsNotNone(archive)
                archive.unlink()
                common.activity_rotation_lineage_path(self.log_path).unlink()
                with self.assertRaisesRegex(
                    RuntimeError,
                    "unexpected active lineage-head control record without lineage",
                ):
                    list(common.stream_logical_activity(self.log_path))

    def test_active_lineage_head_control_tamper_failures(self):
        self._write_active(self._make_entries(0, 4))
        with common.activity_audit_lock_file(self.log_path, shared=False):
            common.rotate_activity_log_unlocked(
                self.log_path,
                max_bytes=1,
                keep_lines=2,
            )

        active_lines = self.log_path.read_bytes().splitlines(keepends=True)
        self.log_path.write_bytes(b"".join(active_lines[1:]))
        with self.assertRaisesRegex(RuntimeError, "missing active lineage-head control record"):
            list(common.stream_logical_activity(self.log_path))

    def test_content_lineage_archive_and_row_tamper_failures(self):
        cases = (
            ("missing_archive", "activity lineage archive is missing"),
            ("modified_gzip", "activity lineage archive gzip digest mismatch"),
            ("sequence_gap", "activity lineage row identity is invalid"),
            ("forked_predecessor", "activity lineage predecessor fork"),
            ("duplicate_transaction", "activity lineage duplicate transaction"),
            ("duplicate_archive", "activity lineage duplicate archive"),
        )
        for case, expected in cases:
            with self.subTest(case=case):
                self.tearDown()
                self.setUp()
                first, second, _first_control = self._two_content_rotations()
                lineage_path = common.activity_rotation_lineage_path(self.log_path)
                rows = self._lineage_rows()

                if case == "missing_archive":
                    second.unlink()
                elif case == "modified_gzip":
                    self._write_gz(second, [{"event_id": "tampered"}])
                elif case == "sequence_gap":
                    rows[1]["sequence"] = 3
                    self._write_lineage_rows(rows)
                elif case == "forked_predecessor":
                    rows[1]["previous_transaction_id"] = "wrong-transaction"
                    self._write_lineage_rows(rows)
                elif case == "duplicate_transaction":
                    rows[1]["transaction_id"] = rows[0]["transaction_id"]
                    self._write_lineage_rows(rows)
                elif case == "duplicate_archive":
                    for key in (
                        "archive_relative_path",
                        "archive_payload_sha256",
                        "archive_gzip_sha256",
                        "archive_byte_count",
                        "archive_line_count",
                    ):
                        rows[1][key] = rows[0][key]
                    self._write_lineage_rows(rows)

                self.assertTrue(lineage_path.exists())
                self.assertTrue(first.exists())
                with self.assertRaisesRegex(RuntimeError, expected):
                    list(common.stream_logical_activity(self.log_path))

    def test_active_lineage_head_stale_tail_and_newest_row_rollback_fail(self):
        cases = (
            ("stale_control", 0, "active lineage-head control record mismatch"),
            ("tail_digest", 2, "active lineage-head retained tail digest mismatch"),
            ("newest_row_archive_rollback", 0, "active lineage-head control record mismatch"),
        )
        for case, keep_lines, expected in cases:
            with self.subTest(case=case):
                self.tearDown()
                self.setUp()
                _first, second, first_control = self._two_content_rotations(
                    keep_lines=keep_lines,
                )
                lineage_path = common.activity_rotation_lineage_path(self.log_path)
                active_lines = self.log_path.read_bytes().splitlines(keepends=True)

                if case == "stale_control":
                    self.log_path.write_bytes(first_control + b"".join(active_lines[1:]))
                elif case == "tail_digest":
                    self.assertGreater(len(active_lines), 1)
                    active_lines[1] = active_lines[1].replace(b"content-1", b"content-X")
                    self.log_path.write_bytes(b"".join(active_lines))
                elif case == "newest_row_archive_rollback":
                    rows = self._lineage_rows()
                    self._write_lineage_rows(rows[:-1])
                    second.unlink()

                self.assertTrue(lineage_path.exists())
                with self.assertRaisesRegex(RuntimeError, expected):
                    list(common.stream_logical_activity(self.log_path))

    def test_newest_row_and_archive_rollback_fails_for_both_keep_lines(self):
        # Planner acceptance: removing the newest lineage row plus its
        # archive from a MULTI-ROW lineage must fail closed for both the
        # keep_lines=1000 and keep_lines=0 writer shapes.
        for keep_lines in (0, 1000):
            with self.subTest(keep_lines=keep_lines):
                self.tearDown()
                self.setUp()
                first, second, _first_control = self._two_content_rotations(
                    keep_lines=keep_lines,
                )
                rows = self._lineage_rows()
                self.assertEqual(len(rows), 2)
                self._write_lineage_rows(rows[:-1])
                second.unlink()
                self.assertTrue(first.exists())
                with self.assertRaisesRegex(
                    RuntimeError,
                    "active lineage-head control record mismatch",
                ):
                    list(common.stream_logical_activity(self.log_path))

    def test_active_control_field_level_tamper_matrix_fails_closed(self):
        # Planner acceptance: every bound control field must be tampered
        # independently, plus stale-control and retained-tail truncation.
        digest_fields = (
            "archive_payload_sha256",
            "archive_gzip_sha256",
            "lineage_sha256",
            "lineage_row_sha256",
            "tail_sha256",
        )
        int_fields = ("sequence", "tail_byte_count", "tail_line_count")
        str_fields = ("transaction_id", "log_name")
        cases = [(field, "digest") for field in digest_fields]
        cases += [(field, "int") for field in int_fields]
        cases += [(field, "str") for field in str_fields]
        cases += [("schema_version", "int")]
        for field, kind in cases:
            with self.subTest(field=field):
                self.tearDown()
                self.setUp()
                self._write_active(self._make_entries(0, 4))
                with common.activity_audit_lock_file(self.log_path, shared=False):
                    common.rotate_activity_log_unlocked(
                        self.log_path,
                        max_bytes=1,
                        keep_lines=2,
                    )
                active_lines = self.log_path.read_bytes().splitlines(keepends=True)
                control = json.loads(active_lines[0])
                if kind == "digest":
                    control[field] = "0" * 64
                elif kind == "int":
                    control[field] = int(control[field]) + 1
                else:
                    control[field] = "tampered-" + str(control[field])
                self.log_path.write_bytes(
                    common._canonical_json_line(control)
                    + b"".join(active_lines[1:])
                )
                with self.assertRaisesRegex(
                    RuntimeError,
                    "active lineage-head control record mismatch",
                ):
                    list(common.stream_logical_activity(self.log_path))

    def test_active_control_retained_tail_truncation_fails_closed(self):
        self._write_active(self._make_entries(0, 4))
        with common.activity_audit_lock_file(self.log_path, shared=False):
            common.rotate_activity_log_unlocked(
                self.log_path,
                max_bytes=1,
                keep_lines=2,
            )
        active_lines = self.log_path.read_bytes().splitlines(keepends=True)
        self.assertGreaterEqual(len(active_lines), 3)
        self.log_path.write_bytes(b"".join(active_lines[:-1]))
        with self.assertRaisesRegex(
            RuntimeError,
            "retained tail is truncated",
        ):
            list(common.stream_logical_activity(self.log_path))

    def test_extra_content_archive_and_second_boundary_exception_fail(self):
        legacy_entries = self._make_entries(0, 1500)
        active_entries = self._make_entries(500, 1800)
        predecessor = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T1450Z.gz"
        self._write_gz(predecessor, legacy_entries)
        self._write_active(active_entries)
        with common.activity_audit_lock_file(self.log_path, shared=False):
            common.rotate_activity_log_unlocked(
                self.log_path,
                max_bytes=1,
                keep_lines=1000,
            )

        extra = self.archive_dir / (
            "ai-activity-log.jsonl-"
            + ("0" * 64)
            + ".gz"
        )
        self._write_gz(extra, [{"event_id": "extra"}])
        with self.assertRaisesRegex(RuntimeError, "content-addressed archives do not match lineage"):
            list(common.stream_logical_activity(self.log_path))
        extra.unlink()

        self._append_active([{"event_id": "after-first"}])
        with common.activity_audit_lock_file(self.log_path, shared=False):
            common.rotate_activity_log_unlocked(
                self.log_path,
                max_bytes=1,
                keep_lines=0,
            )
        lineage_path = common.activity_rotation_lineage_path(self.log_path)
        rows = self._lineage_rows()
        rows[1]["boundary_normalization"] = dict(rows[0]["boundary_normalization"])
        lineage_path.write_text(
            "".join(common._canonical_json_line(row).decode("utf-8") for row in rows),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(RuntimeError, "invalid boundary normalization|second boundary"):
            list(common.stream_logical_activity(self.log_path))

    def test_invalid_overlaps_rejected(self):
        # 999 lines of overlap
        entries1_999 = self._make_entries(0, 1499)
        entries2_999 = self._make_entries(500, 1499)
        f1 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T0358Z.gz"
        f2 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T1130Z.gz"
        self._write_gz(f1, entries1_999)
        self._write_gz(f2, entries2_999)
        with self.assertRaisesRegex(RuntimeError, "duplicate across sources|payload mismatch|Invalid overlap length|Non-collapsible 1000-line overlap"):
            list(common.stream_logical_activity(self.log_path))

        f1.unlink()
        f2.unlink()

        # 1001 lines of overlap
        entries1_1001 = self._make_entries(0, 1501)
        entries2_1001 = self._make_entries(500, 1501)
        self._write_gz(f1, entries1_1001)
        self._write_gz(f2, entries2_1001)
        with self.assertRaisesRegex(RuntimeError, "duplicate across sources|payload mismatch|Invalid overlap length|Non-collapsible 1000-line overlap"):
            list(common.stream_logical_activity(self.log_path))

        f1.unlink()
        f2.unlink()

        # Content differs by 1 byte in overlap
        entries1 = self._make_entries(0, 1500)
        entries2 = self._make_entries(500, 1500)
        entries2[0]["message"] = "different content"
        self._write_gz(f1, entries1)
        self._write_gz(f2, entries2)
        with self.assertRaisesRegex(RuntimeError, "duplicate across sources|payload mismatch|Invalid overlap length|Non-collapsible 1000-line overlap|mismatch in 1000-line candidate"):
            list(common.stream_logical_activity(self.log_path))

        f1.unlink()
        f2.unlink()

        # Unknown filename format with overlap
        entries1 = self._make_entries(0, 1500)
        entries2 = self._make_entries(500, 1500)
        f1_bad = self.archive_dir / "ai-activity-log.jsonl-custom-format.gz"
        self._write_gz(f1_bad, entries1)
        self._write_gz(f2, entries2)
        with self.assertRaisesRegex(RuntimeError, "duplicate across sources|payload mismatch|Invalid overlap length|Non-collapsible 1000-line overlap|Unknown source format"):
            list(common.stream_logical_activity(self.log_path))

    def test_strict_name_sequence_violation_rejected(self):
        f1 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T0358Z.gz"
        f2 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T1130Z.gz"
        entries1 = self._make_entries(0, 1500)
        entries2 = self._make_entries(500, 1500)
        self._write_gz(f1, entries1)
        self._write_gz(f2, entries2)

        with mock.patch("common.activity_audit_source_paths_unlocked", return_value=[f2, f1]):
            with self.assertRaisesRegex(RuntimeError, "Strict name sequence violation"):
                list(common.stream_logical_activity(self.log_path))

    def test_duplicate_checks_and_payload_mismatch(self):
        entries1 = [{"event_id": "dup", "payload": "A"}]
        entries2 = [{"event_id": "dup", "payload": "B"}]
        f1 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T0358Z.gz"
        f2 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T1130Z.gz"
        self._write_gz(f1, entries1)
        self._write_gz(f2, entries2)
        with self.assertRaisesRegex(RuntimeError, "payload mismatch"):
            list(common.stream_logical_activity(self.log_path))

        f1.unlink()
        f2.unlink()

        entries = [{"event_id": "dup"}, {"event_id": "dup"}]
        self._write_gz(f1, entries)
        with self.assertRaisesRegex(RuntimeError, "duplicate activity event_id"):
            list(common.stream_logical_activity(self.log_path))

        f1.unlink()

        entries = self._make_entries(0, 1500)
        entries[600] = entries[500]
        self._write_gz(f1, entries)
        with self.assertRaisesRegex(RuntimeError, "duplicate activity event_id"):
            list(common.stream_logical_activity(self.log_path))

        f1.unlink()

        entries1 = self._make_entries(0, 1500)
        entries2 = self._make_entries(500, 1500)
        f1_ca = self.archive_dir / "ai-activity-log.jsonl-a5c3586ee6a53b62a47dfb199587d809284961f56705e05e9ccf1bd7c3178afe.gz"
        f2_ca = self.archive_dir / "ai-activity-log.jsonl-b5c3586ee6a53b62a47dfb199587d809284961f56705e05e9ccf1bd7c3178afe.gz"
        self._write_gz(f1_ca, entries1)
        self._write_gz(f2_ca, entries2)
        with self.assertRaisesRegex(RuntimeError, "duplicate across sources|payload mismatch|Non-collapsible 1000-line overlap|content-addressed archives do not match lineage"):
            list(common.stream_logical_activity(self.log_path))

    def test_corruptions_and_security(self):
        f1 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T0358Z.gz"
        f1.write_bytes(b"invalid gzip bytes")
        with self.assertRaisesRegex(RuntimeError, "Truncated or corrupt gzip"):
            list(common.stream_logical_activity(self.log_path))

        f1.unlink()

        f1 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T0358Z.gz"
        with gzip.open(f1, "wt", encoding="utf-8") as handle:
            handle.write("{bad json}\n")
        with self.assertRaisesRegex(RuntimeError, "Bad JSON"):
            list(common.stream_logical_activity(self.log_path))

        f1.unlink()

        f1 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T0358Z.gz"
        target = self.root / "some-file"
        target.write_text("{}", encoding="utf-8")
        f1.symlink_to(target)
        with self.assertRaisesRegex(
            RuntimeError,
            "path contains a symlink|source leaf cannot be a symlink",
        ):
            list(common.stream_logical_activity(self.log_path))

    def test_active_log_symlink_is_rejected_before_leaf_resolution(self):
        target = self.root / "external-activity.jsonl"
        target.write_text(
            json.dumps({"event_id": "must-not-follow"}) + "\n",
            encoding="utf-8",
        )
        self.log_path.symlink_to(target)

        stream = common.stream_logical_activity(self.log_path)
        with self.assertRaisesRegex(
            RuntimeError,
            "(?:path contains a symlink|source leaf cannot be a symlink)",
        ):
            next(stream)

    def test_dangling_lineage_symlink_fails_closed(self):
        self._write_active([{"event_id": "active"}])
        lineage_path = common.activity_rotation_lineage_path(self.log_path)
        lineage_path.parent.mkdir(parents=True, exist_ok=True)
        lineage_path.symlink_to(self.root / "missing-lineage.jsonl")

        with self.assertRaises(common.ActivityAuditInvariantError) as ctx:
            list(common.stream_logical_activity(self.log_path))

        self.assertEqual(
            ctx.exception.diagnostic["invariant"],
            "activity_source_path",
        )

    def test_archive_parent_symlink_fails_closed(self):
        external_archive_dir = self.root / "external-archives"
        external_archive_dir.mkdir()
        self.archive_dir.rmdir()
        self.archive_dir.symlink_to(external_archive_dir, target_is_directory=True)
        self._write_gz(
            self.archive_dir / "ai-activity-log.jsonl-2026-07-16T1450Z.gz",
            [{"event_id": "external"}],
        )

        with self.assertRaises(common.ActivityAuditInvariantError) as ctx:
            list(common.stream_logical_activity(self.log_path))

        self.assertEqual(
            ctx.exception.diagnostic["invariant"],
            "activity_source_path",
        )

    def test_active_log_symlink_swap_during_leaf_guard_is_rejected(self):
        self._write_active([{"event_id": "original"}])
        target = self.root / "external-activity.jsonl"
        target.write_text(
            json.dumps({"event_id": "redirected"}) + "\n",
            encoding="utf-8",
        )
        real_is_symlink = Path.is_symlink
        swapped = False

        def swap_after_leaf_check(path: Path) -> bool:
            nonlocal swapped
            result = real_is_symlink(path)
            if path == self.log_path and not swapped:
                swapped = True
                self.log_path.unlink()
                self.log_path.symlink_to(target)
            return result

        with mock.patch.object(
            Path,
            "is_symlink",
            autospec=True,
            side_effect=swap_after_leaf_check,
        ):
            with self.assertRaisesRegex(
                RuntimeError,
                "(?:activity audit source leaf|canonical activity-audit data file) "
                "cannot be a symlink|activity audit source path contains a symlink",
            ):
                list(common.stream_logical_activity(self.log_path))
        self.assertTrue(swapped)

    def test_source_replacement_and_mutation_during_read(self):
        f1 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T0358Z.gz"
        entries = self._make_entries(0, 100)
        self._write_gz(f1, entries)

        real_final_validation = common._assert_activity_sources_stable_unlocked

        def mutate_before_final_validation(log_path, sources, snapshots):
            f1.write_bytes(b"some new mutated bytes that change size and contents")
            return real_final_validation(log_path, sources, snapshots)

        with mock.patch.object(
            common,
            "_assert_activity_sources_stable_unlocked",
            mutate_before_final_validation,
        ):
            gen = common.stream_logical_activity(self.log_path)
            with self.assertRaisesRegex(
                RuntimeError,
                "Source mutated or truncated during validation",
            ):
                next(gen)

    def test_os_replace_to_different_inode_during_read(self):
        f1 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T0358Z.gz"
        entries = self._make_entries(0, 1500)
        self._write_gz(f1, entries)

        f_temp = self.root / "temp-replace.gz"
        self._write_gz(f_temp, entries)
        real_final_validation = common._assert_activity_sources_stable_unlocked

        def replace_before_final_validation(log_path, sources, snapshots):
            os.replace(f_temp, f1)
            return real_final_validation(log_path, sources, snapshots)

        with mock.patch.object(
            common,
            "_assert_activity_sources_stable_unlocked",
            replace_before_final_validation,
        ):
            gen = common.stream_logical_activity(self.log_path)
            with self.assertRaisesRegex(
                RuntimeError,
                "Source replaced during validation",
            ):
                next(gen)

    def test_same_inode_same_size_mtime_mutation_during_read(self):
        f1 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T0358Z.gz"
        entries = self._make_entries(0, 1500)
        self._write_gz(f1, entries)

        real_final_validation = common._assert_activity_sources_stable_unlocked

        def mutate_before_final_validation(log_path, sources, snapshots):
            stat_before = f1.stat()
            mutated_raw = bytearray(f1.read_bytes())
            mutated_raw[-10] ^= 1
            f1.write_bytes(bytes(mutated_raw))
            os.utime(
                f1,
                ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns),
            )
            return real_final_validation(log_path, sources, snapshots)

        with mock.patch.object(
            common,
            "_assert_activity_sources_stable_unlocked",
            mutate_before_final_validation,
        ):
            gen = common.stream_logical_activity(self.log_path)
            with self.assertRaisesRegex(
                RuntimeError,
                "Source content changed during validation",
            ):
                next(gen)

    def test_aba_mutation_cannot_change_bytes_parsed_into_snapshot(self):
        original = b'{"event_id":"original"}\n'
        attacker = b'{"event_id":"attacker"}\n'
        self.assertEqual(len(original), len(attacker))
        self.log_path.write_bytes(original)
        stat_before = self.log_path.stat()
        real_hash = common._sha256_file_descriptor
        hash_calls = 0

        def mutate_after_first_hash(descriptor: int) -> str:
            nonlocal hash_calls
            hash_calls += 1
            if hash_calls == 1:
                digest = real_hash(descriptor)
                self.log_path.write_bytes(attacker)
                os.utime(
                    self.log_path,
                    ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns),
                )
                return digest
            if hash_calls == 2:
                self.log_path.write_bytes(original)
                os.utime(
                    self.log_path,
                    ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns),
                )
            return real_hash(descriptor)

        with mock.patch.object(
            common,
            "_sha256_file_descriptor",
            side_effect=mutate_after_first_hash,
        ):
            entries = list(common.stream_logical_activity(self.log_path))

        self.assertGreaterEqual(hash_calls, 2)
        self.assertEqual([entry[0]["event_id"] for entry in entries], ["original"])
        self.assertEqual(self.log_path.read_bytes(), original)

    def test_late_validation_failure_precedes_first_row_and_collapse_callback(self):
        entries = self._make_entries(0, 1500)
        successor_entries = self._make_entries(500, 1001)
        predecessor = (
            self.archive_dir / "ai-activity-log.jsonl-2026-07-16T0358Z.gz"
        )
        successor = (
            self.archive_dir / "ai-activity-log.jsonl-2026-07-16T1130Z.gz"
        )
        self._write_gz(predecessor, entries)
        with gzip.open(successor, "wt", encoding="utf-8") as handle:
            for entry in successor_entries:
                handle.write(json.dumps(entry) + "\n")
            handle.write("{bad late json}\n")
        callbacks = []
        stream = common.stream_logical_activity(
            self.log_path,
            on_collapse=lambda *args: callbacks.append(args),
        )

        with self.assertRaisesRegex(RuntimeError, "Bad JSON"):
            next(stream)
        self.assertEqual(callbacks, [])

    def test_islice_cannot_hide_late_validation_failure(self):
        self.log_path.write_text(
            json.dumps({"event_id": "first", "message": "must-not-return"})
            + "\n{bad late json}\n",
            encoding="utf-8",
        )

        stream = common.stream_logical_activity(self.log_path)
        with self.assertRaisesRegex(RuntimeError, "Bad JSON"):
            list(islice(stream, 1))

    def test_duplicate_json_keys_rejected_before_first_row_in_active_and_gzip(self):
        ambiguous_rows = {
            "top-level": (
                '{"event_id":"first","event_id":"second",'
                '"message":"ambiguous"}\n'
            ),
            "nested": (
                '{"event_id":"nested","metadata":{"role":"a",'
                '"role":"b"}}\n'
            ),
        }
        for source_kind in ("active", "gzip"):
            for shape, ambiguous in ambiguous_rows.items():
                with self.subTest(source=source_kind, shape=shape):
                    self.log_path.unlink(missing_ok=True)
                    for archive in self.archive_dir.glob("*.gz"):
                        archive.unlink()
                    if source_kind == "active":
                        source = self.log_path
                        source.write_text(ambiguous, encoding="utf-8")
                    else:
                        source = (
                            self.archive_dir
                            / "ai-activity-log.jsonl-2026-07-16T0358Z.gz"
                        )
                        with gzip.open(source, "wt", encoding="utf-8") as handle:
                            handle.write(ambiguous)
                    before = source.read_bytes()
                    stream = common.stream_logical_activity(self.log_path)
                    with self.assertRaisesRegex(
                        RuntimeError,
                        "duplicate JSON key.*" + re.escape(str(source)) + ":1",
                    ):
                        next(stream)
                    self.assertEqual(source.read_bytes(), before)

    def test_activity_control_records_reject_duplicate_json_keys(self):
        self.log_path.write_text(
            '{"record_type":"activity_rotation_head",'
            '"record_type":"activity_rotation_head"}\n',
            encoding="utf-8",
        )
        with self.assertRaisesRegex(RuntimeError, "duplicate JSON key"):
            list(common.stream_logical_activity(self.log_path))
        self.log_path.unlink()

        intent_path = common.activity_rotation_intent_path(self.log_path)
        common.ensure_parent(intent_path)
        intent_path.write_text(
            '{"schema_version":2,"schema_version":2}\n',
            encoding="utf-8",
        )
        with self.assertRaisesRegex(RuntimeError, "intent is unreadable"):
            common._load_activity_rotation_intent(self.log_path)
        intent_path.unlink()

        lineage_path = common.activity_rotation_lineage_path(self.log_path)
        common.ensure_parent(lineage_path)
        lineage_path.write_text(
            '{"sequence":1,"sequence":1}\n',
            encoding="utf-8",
        )
        with self.assertRaisesRegex(RuntimeError, "lineage row is unreadable"):
            common._load_activity_rotation_lineage_unlocked(self.log_path)
        lineage_path.unlink()

        resolutions_path = common.activity_rotation_resolutions_path(
            self.log_path
        )
        common.ensure_parent(resolutions_path)
        resolutions_path.write_text(
            '{"sequence":1,"sequence":1}\n',
            encoding="utf-8",
        )
        with self.assertRaisesRegex(RuntimeError, "resolution row is unreadable"):
            common._load_activity_rotation_resolutions_unlocked(self.log_path)

    def test_validation_snapshot_memory_is_bounded_by_window_not_history(self):
        row_count = 12000
        payload = "x" * 2048
        with self.log_path.open("w", encoding="utf-8") as handle:
            for index in range(row_count):
                handle.write(
                    json.dumps(
                        {
                            "event_id": f"bounded-{index:05d}",
                            "payload": payload,
                        },
                        separators=(",", ":"),
                    )
                    + "\n"
                )

        tracemalloc.start()
        try:
            observed = sum(
                1 for _entry in common.stream_logical_activity(self.log_path)
            )
            _current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(observed, row_count)
        self.assertLess(peak, 12 * 1024 * 1024)

    def test_content_addressed_validation_memory_is_bounded_by_window(self):
        row_count = 12000
        payload = "x" * 2048
        with self.log_path.open("w", encoding="utf-8") as handle:
            for index in range(row_count):
                handle.write(
                    json.dumps(
                        {
                            "event_id": f"content-bounded-{index:05d}",
                            "payload": payload,
                        },
                        separators=(",", ":"),
                    )
                    + "\n"
                )
        with common.activity_audit_lock_file(self.log_path, shared=False):
            archive = common.rotate_activity_log_unlocked(
                self.log_path,
                max_bytes=1,
                keep_lines=0,
            )
        self.assertIsNotNone(archive)

        import gc

        gc.collect()
        tracemalloc.start()
        try:
            observed = sum(
                1 for _entry in common.stream_logical_activity(self.log_path)
            )
            _current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(observed, row_count)
        self.assertLess(peak, 12 * 1024 * 1024)

    def test_simultaneous_and_reentrant_readers(self):
        f1 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T0358Z.gz"
        f2 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T1130Z.gz"
        entries1 = self._make_entries(0, 1500)
        entries2 = self._make_entries(500, 1500)
        self._write_gz(f1, entries1)
        self._write_gz(f2, entries2)

        import threading

        # 1. Real two-thread barrier test
        barrier = threading.Barrier(2)
        errors = []

        def worker_thread():
            try:
                # Wait for both threads to start simultaneously
                barrier.wait()
                results = list(common.stream_logical_activity(self.log_path))
                # Validate length and content
                if len(results) != 2000:
                    errors.append(f"Expected 2000 results, got {len(results)}")
            except Exception as exc:
                errors.append(str(exc))

        t1 = threading.Thread(target=worker_thread)
        t2 = threading.Thread(target=worker_thread)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        self.assertEqual(errors, [], f"Threaded execution failed: {errors}")

        # 2. Nested read test: nested read invoked from on_collapse callback with nested callback disabled
        nested_results = []
        nested_run_completed = False

        def on_collapse(prev_p, next_p, lines, bytes_count, digest):
            nonlocal nested_run_completed
            if not nested_run_completed:
                # Trigger nested read with on_collapse = None (callback disabled!)
                nested_list = list(common.stream_logical_activity(self.log_path, on_collapse=None))
                nested_results.extend(nested_list)
                nested_run_completed = True

        outer_results = list(common.stream_logical_activity(self.log_path, on_collapse=on_collapse))
        self.assertTrue(nested_run_completed)
        self.assertEqual(len(outer_results), 2000)
        self.assertEqual(len(nested_results), 2000)
        self.assertEqual(
            [e[0]["event_id"] for e in outer_results],
            [e[0]["event_id"] for e in nested_results]
        )

    def test_overlap_failures_without_event_ids(self):
        # Generate logs with NO event_id (e.g. just raw messages)
        no_id_entries = [{"message": f"line {i}"} for i in range(1500)]

        # 1) Exact 1000-line overlap (should succeed and collapse 1000 lines)
        f1 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T0358Z.gz"
        f2 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T1130Z.gz"

        self._write_gz(f1, no_id_entries)
        # Suffix of f1 has lines 500 to 1499 (1000 lines). So f2 starts with lines 500 to 1499.
        f2_entries = no_id_entries[500:] + [{"message": f"extra {i}"} for i in range(500)]
        self._write_gz(f2, f2_entries)

        res = list(common.stream_logical_activity(self.log_path))
        self.assertEqual(len(res), 2000) # 1500 (f1) + 1000 (f2 minus 1000 collapsed)

        f1.unlink()
        f2.unlink()

        # 2) 999-line overlap (should fail closed)
        f1 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T0358Z.gz"
        f2 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T1130Z.gz"
        self._write_gz(f1, no_id_entries)
        # Suffix of f1 of length 999 is lines 501 to 1499.
        f2_entries = no_id_entries[501:] + [{"message": f"extra {i}"} for i in range(500)]
        self._write_gz(f2, f2_entries)
        with self.assertRaisesRegex(RuntimeError, "Invalid overlap length 999"):
            list(common.stream_logical_activity(self.log_path))

        f1.unlink()
        f2.unlink()

        # 3) 1001-line overlap (should fail closed)
        f1 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T0358Z.gz"
        f2 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T1130Z.gz"
        self._write_gz(f1, no_id_entries)
        # Suffix of f1 of length 1001 is lines 499 to 1499.
        f2_entries = no_id_entries[499:] + [{"message": f"extra {i}"} for i in range(500)]
        self._write_gz(f2, f2_entries)
        with self.assertRaisesRegex(RuntimeError, "Invalid overlap length 1001"):
            list(common.stream_logical_activity(self.log_path))

        f1.unlink()
        f2.unlink()

        # 4) One-byte mismatch in 1000-line overlap (should fail closed)
        f1 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T0358Z.gz"
        f2 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T1130Z.gz"
        self._write_gz(f1, no_id_entries)
        f2_entries = no_id_entries[500:] + [{"message": f"extra {i}"} for i in range(500)]
        # Mutate one byte in f2's overlap prefix
        f2_entries[0]["message"] = "line 500 mutated"
        self._write_gz(f2, f2_entries)
        with self.assertRaisesRegex(RuntimeError, "Invalid overlap length|mismatch in 1000-line candidate"):
            list(common.stream_logical_activity(self.log_path))

        f1.unlink()
        f2.unlink()

        # 5) Non-adjacent matching older tail (should fail closed)
        f1 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T0358Z.gz"
        f2 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T1130Z.gz"
        f3 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T1301Z.gz"

        # Write f1
        self._write_gz(f1, no_id_entries)
        # Write f2 with completely different content (no overlap with f1)
        f2_entries = [{"message": f"diff {i}"} for i in range(1500)]
        self._write_gz(f2, f2_entries)
        # Write f3 with prefix matching f1's suffix (1000 lines)
        f3_entries = no_id_entries[500:] + [{"message": f"extra {i}"} for i in range(500)]
        self._write_gz(f3, f3_entries)

        with self.assertRaisesRegex(RuntimeError, "Matching non-adjacent older tail detected"):
            list(common.stream_logical_activity(self.log_path))

        f1.unlink()
        f2.unlink()
        f3.unlink()

        # 6) Unknown format file immediately rejected without overlap
        f_unknown = self.archive_dir / "ai-activity-log.jsonl-unknown.gz"
        f_unknown.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "Unknown source format"):
            list(common.stream_logical_activity(self.log_path))
        f_unknown.unlink()

    def test_truncated_and_corrupt_gzip(self):
        f1 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T0358Z.gz"

        # 1. Valid gzip that is then truncated
        entries = [{"message": f"line {i}"} for i in range(100)]
        self._write_gz(f1, entries)

        # Read raw bytes and write only first half of it
        raw_bytes = f1.read_bytes()
        f1.write_bytes(raw_bytes[:len(raw_bytes)//2])

        with self.assertRaisesRegex(RuntimeError, "Truncated or corrupt gzip/file"):
            list(common.stream_logical_activity(self.log_path))

        f1.unlink()

    def test_gzip_invalid_utf8(self):
        f1 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T0358Z.gz"

        # Write invalid UTF-8 bytes to gzip
        import gzip
        with gzip.open(f1, "wb") as f:
            f.write(b"{\"message\": \"hello\"}\n")
            f.write(b"\xff\xff\xff\n") # invalid UTF-8

        with self.assertRaisesRegex(RuntimeError, "Bad UTF-8"):
            list(common.stream_logical_activity(self.log_path))

        f1.unlink()

    def test_incident_minimized_fixture_overlap(self):
        f1 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T0358Z.gz"
        f2 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T1130Z.gz"

        # 500 prefix lines in f1
        entries1 = [{"message": f"prefix {i}"} for i in range(500)]

        # 1000 lines of overlap: 100 with event_id, 900 without
        overlap = []
        for i in range(1000):
            if i % 10 == 0:
                overlap.append({"event_id": f"evt-{i}", "message": f"overlap event {i}"})
            else:
                overlap.append({"message": f"overlap non-event {i}"})

        entries1.extend(overlap)
        self._write_gz(f1, entries1)

        # f2 has the 1000 overlap lines plus 500 suffix lines
        entries2 = list(overlap)
        entries2.extend([{"message": f"suffix {i}"} for i in range(500)])
        self._write_gz(f2, entries2)

        # New logical reader returns 100 event IDs exactly once and preserves all non-overlap lines
        res = list(common.stream_logical_activity(self.log_path))

        # Total rows: 500 (prefix) + 1000 (overlap) + 500 (suffix) = 2000
        self.assertEqual(len(res), 2000)

        # Verify the 100 event IDs are returned exactly once
        yielded_ids = [entry["event_id"] for entry, _, _ in res if "event_id" in entry]
        self.assertEqual(len(yielded_ids), 100)
        self.assertEqual(len(set(yielded_ids)), 100)

        # Demonstrate that if we don't collapse (by introducing 1-byte difference in overlap),
        # it fails with duplicate event ID
        # Mutate f2's overlap by 1 byte
        entries2[1]["message"] = "mutated overlap line"
        self._write_gz(f2, entries2)

        with self.assertRaisesRegex(RuntimeError, "duplicate across sources|payload mismatch|mismatch in 1000-line candidate"):
            list(common.stream_logical_activity(self.log_path))

        f1.unlink()
        f2.unlink()

    def test_inserted_1609_adjacent_lineage_and_non_adjacent_failures(self):
        # 1. Successful case: T1450Z -> T1609Z -> active (produces adjacent folds without false non-adjacent failure)
        f_1450 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T1450Z.gz"
        f_1609 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T1609Z.gz"

        overlap_1 = [{"message": f"overlap_1_{i}"} for i in range(1000)]
        overlap_2 = [{"message": f"overlap_2_{i}"} for i in range(1000)]

        # f_1450: length 1001. suffix (last 1000 lines) is overlap_1.
        entries_1450 = [{"message": "extra_1450"}] + overlap_1
        self._write_gz(f_1450, entries_1450)

        # f_1609: prefix (first 1000 lines) is overlap_1. suffix (last 1000 lines) is overlap_2.
        entries_1609 = overlap_1 + overlap_2
        self._write_gz(f_1609, entries_1609)

        # active (log_path): prefix is overlap_2.
        entries_active = overlap_2 + [{"message": "extra_active"}]
        self.log_path.write_text(
            "\n".join(json.dumps(e) for e in entries_active) + "\n",
            encoding="utf-8"
        )

        # Run logical activity streaming
        res = list(common.stream_logical_activity(self.log_path))
        # Expected logical entries count: 1 + 1000 (overlap_1) + 1000 (overlap_2) + 1 = 2002
        self.assertEqual(len(res), 2002)

        # Clean up files
        f_1450.unlink()
        f_1609.unlink()
        if self.log_path.exists():
            self.log_path.unlink()

        # 2. Failure case: a truly older non-adjacent match must fail
        f_older = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T0358Z.gz"
        f_1450 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T1450Z.gz"
        f_1609 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T1609Z.gz"

        # f_older has overlap_1 as suffix
        entries_older = [{"message": f"older_{i}"} for i in range(500)] + overlap_1
        self._write_gz(f_older, entries_older)

        # f_1450 has completely different content (no overlap_1)
        entries_1450 = [{"message": f"diff_1450_{i}"} for i in range(1001)]
        self._write_gz(f_1450, entries_1450)

        # f_1609 prefix matches overlap_1 (which matches f_older's suffix, not its immediate predecessor f_1450's suffix)
        entries_1609 = overlap_1 + overlap_2
        self._write_gz(f_1609, entries_1609)

        # active log prefix matches overlap_2
        entries_active = overlap_2 + [{"message": "extra_active"}]
        self.log_path.write_text(
            "\n".join(json.dumps(e) for e in entries_active) + "\n",
            encoding="utf-8"
        )

        with self.assertRaisesRegex(RuntimeError, "Matching non-adjacent older tail detected"):
            list(common.stream_logical_activity(self.log_path))

        # Clean up
        f_older.unlink()
        f_1450.unlink()
        f_1609.unlink()
        if self.log_path.exists():
            self.log_path.unlink()

    def test_content_archive_non_adjacent_tail_diagnostic_is_structured_and_bounded(
        self,
    ):
        f_1609 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T1609Z.gz"
        f_2337 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T2337Z.gz"
        older_tail = [{"message": f"older-tail-{index}"} for index in range(1000)]
        self._write_gz(
            f_1609,
            [{"message": f"older-prefix-{index}"} for index in range(50)]
            + older_tail,
        )
        self._write_gz(
            f_2337,
            [{"message": f"newer-unrelated-{index}"} for index in range(1200)],
        )
        content_archive = self._write_registered_content_archive(
            None,
            older_tail + [{"message": "content-tail"}],
        )

        real_loads = common.strict_activity_json_loads
        decoded_rows = 0

        def counting_loads(payload):
            nonlocal decoded_rows
            decoded_rows += 1
            return real_loads(payload)

        with mock.patch.object(common, "strict_activity_json_loads", counting_loads):
            with self.assertRaises(common.ActivityAuditInvariantError) as ctx:
                list(common.stream_logical_activity(self.log_path))

        # Bounded by structure, not by time: the diagnostic decodes each
        # fixture row at most once, never quadratically.
        fixture_rows = 1050 + 1200 + 1001
        self.assertLessEqual(decoded_rows, fixture_rows)
        diagnostic = ctx.exception.diagnostic
        self.assertEqual(
            diagnostic["record_type"],
            "pantheon.activity.fail_closed.v1",
        )
        self.assertEqual(diagnostic["invariant"], "activity_non_adjacent_tail")
        self.assertEqual(len(diagnostic["evidence_sha256"]), 64)
        evidence = diagnostic["evidence"]
        self.assertEqual(evidence["matched_source"], str(f_1609))
        self.assertEqual(evidence["current_source"], str(content_archive))
        self.assertEqual(evidence["immediate_predecessor"], str(f_2337))
        self.assertEqual(
            evidence["prefix_1000_sha256"],
            evidence["matched_suffix_1000_sha256"],
        )

    def test_recover_status_activity_outbox_integration(self):
        import sys
        sys.path.append(str(common.ROOT / "scripts"))
        import ai_status

        old_status_root = getattr(ai_status, "STATUS_ROOT", None)
        old_status_file = getattr(ai_status, "STATUS_FILE", None)
        old_log_file = getattr(ai_status, "LOG_FILE", None)

        ai_status.STATUS_ROOT = self.root
        ai_status.STATUS_FILE = self.root / "ai-status.json"
        ai_status.LOG_FILE = self.root / "ai-activity-log.jsonl"

        old_env = os.environ.get("PANTHEON_STATUS_ROOT")
        os.environ["PANTHEON_STATUS_ROOT"] = str(self.root)
        old_event_log = os.environ.pop("PANTHEON_TASK_STATE_EVENT_LOG", None)
        old_identity = os.environ.pop("PANTHEON_CANONICAL_TASK_STATE_IDENTITY_JSON", None)
        old_store_mode = os.environ.pop("PANTHEON_TASK_STATE_STORE_MODE", None)
        try:
            # We must create a dummy ai-status.json in self.root
            status_json_path = self.root / "ai-status.json"
            dummy_state = {
                "schema_version": 1,
                "agents": [],
                "tasks": [],
                "incidents": [],
                "status_activity_outbox": None
            }
            status_json_path.write_text(json.dumps(dummy_state), encoding="utf-8")

            # 1. Identical already-present payload via logical overlap is idempotent and clears
            # Create a 1000-line overlap between f1 and f2
            f1 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T0358Z.gz"
            f2 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T1130Z.gz"

            no_id_entries = [{"message": f"line {i}"} for i in range(1500)]
            # Add one event with event_id in the overlap (e.g. line 500)
            target_event = {"event_id": "event-outbox-1", "message": "hello outbox"}
            no_id_entries[500] = target_event
            self._write_gz(f1, no_id_entries)

            # Same suffix in f2 starts at 500
            f2_entries = no_id_entries[500:] + [{"message": f"extra {i}"} for i in range(500)]
            self._write_gz(f2, f2_entries)

            # Write target_event to the outbox state
            outbox_payload = {
                "schema_version": 1,
                "transaction_id": "ai-status-tx-" + common._canonical_json_sha256([target_event]),
                "events": [target_event]
            }
            dummy_state["status_activity_outbox"] = outbox_payload
            status_json_path.write_text(json.dumps(dummy_state), encoding="utf-8")

            # Now call recover_status_activity_outbox
            # It should return True (outbox recovered) and clear the outbox
            res = ai_status.recover_status_activity_outbox(dummy_state)
            self.assertTrue(res)
            self.assertIsNone(dummy_state["status_activity_outbox"])

            # Read back state from disk and verify it's cleared
            disk_state = json.loads(status_json_path.read_text(encoding="utf-8"))
            self.assertIsNone(disk_state["status_activity_outbox"])

            # 2. Mismatched payload rejects
            # Modify target_event to mismatch
            mismatched_event = {"event_id": "event-outbox-1", "message": "mismatched hello"}
            outbox_payload_mismatch = {
                "schema_version": 1,
                "transaction_id": "ai-status-tx-" + common._canonical_json_sha256([mismatched_event]),
                "events": [mismatched_event]
            }
            dummy_state["status_activity_outbox"] = outbox_payload_mismatch
            status_json_path.write_text(json.dumps(dummy_state), encoding="utf-8")

            with self.assertRaisesRegex(RuntimeError, "activity outbox payload conflict"):
                ai_status.recover_status_activity_outbox(dummy_state)

            # Verify outbox state is unchanged on disk
            disk_state = json.loads(status_json_path.read_text(encoding="utf-8"))
            self.assertEqual(disk_state["status_activity_outbox"], outbox_payload_mismatch)

            # 3. Corruption/source replacement leaves outbox and state bytes unchanged
            # Let's restore the valid outbox payload
            dummy_state["status_activity_outbox"] = outbox_payload_mismatch
            status_json_path.write_text(json.dumps(dummy_state), encoding="utf-8")

            # Truncate f1 to corrupt it
            f1.write_bytes(b"corrupt header bytes")

            with self.assertRaisesRegex(RuntimeError, "Truncated or corrupt gzip/file"):
                ai_status.recover_status_activity_outbox(dummy_state)

            # Verify outbox state on disk is still unchanged
            disk_state = json.loads(status_json_path.read_text(encoding="utf-8"))
            self.assertEqual(disk_state["status_activity_outbox"], outbox_payload_mismatch)

        finally:
            if old_env is not None:
                os.environ["PANTHEON_STATUS_ROOT"] = old_env
            else:
                os.environ.pop("PANTHEON_STATUS_ROOT", None)
            if old_event_log is not None:
                os.environ["PANTHEON_TASK_STATE_EVENT_LOG"] = old_event_log
            if old_identity is not None:
                os.environ["PANTHEON_CANONICAL_TASK_STATE_IDENTITY_JSON"] = old_identity
            if old_store_mode is not None:
                os.environ["PANTHEON_TASK_STATE_STORE_MODE"] = old_store_mode
            if old_status_root is not None:
                ai_status.STATUS_ROOT = old_status_root
            if old_status_file is not None:
                ai_status.STATUS_FILE = old_status_file
            if old_log_file is not None:
                ai_status.LOG_FILE = old_log_file

    def _rotate_into_archives(self, entries: list[dict]) -> None:
        config = {
            "paths": {
                "activity_log": str(self.log_path),
                "activity_log_rotate_bytes": 1,
            }
        }
        for entry in entries:
            common.write_activity_log(config, entry)

    def _recent_digests(self, event_ids: set[str], not_before: float) -> dict[str, str]:
        with common.activity_audit_lock_file(
            self.log_path, shared=False, nonblocking=False
        ):
            return common.recent_activity_event_digests_unlocked(
                self.log_path, event_ids, not_before=not_before
            )

    def test_lineage_chain_still_detects_a_rewritten_middle_row(self):
        self._rotate_into_archives([{"event_id": f"chain-{i}"} for i in range(4)])
        lineage_path = common.activity_rotation_lineage_path(self.log_path)
        lines = lineage_path.read_bytes().splitlines(keepends=True)
        self.assertGreaterEqual(len(lines), 3)
        common._load_activity_rotation_lineage_unlocked(self.log_path)

        # Same row content, different bytes: only the next row's chain digest
        # can notice.
        lines[1] = (json.dumps(json.loads(lines[1])) + "\n").encode("utf-8")
        lineage_path.write_bytes(b"".join(lines))
        with self.assertRaisesRegex(RuntimeError, "lineage previous digest mismatch"):
            common._load_activity_rotation_lineage_unlocked(self.log_path)

    def test_recent_event_lookup_reads_only_archives_newer_than_the_events(self):
        self._rotate_into_archives(
            [{"event_id": "archived-event"}, {"event_id": "later-event"}]
        )
        self.assertEqual(
            set(self._recent_digests({"archived-event"}, not_before=0)),
            {"archived-event"},
        )
        two_hours_ago = time.time() - 7200
        for archive in self.archive_dir.glob("*.gz"):
            os.utime(archive, (two_hours_ago, two_hours_ago))
        self.assertEqual(
            self._recent_digests({"archived-event"}, not_before=time.time() - 3600),
            {},
        )

    def test_recent_logical_activity_keeps_append_order_and_skips_old_archives(self):
        ids = [f"ordered-{index}" for index in range(6)]
        self._rotate_into_archives([{"event_id": event_id} for event_id in ids])
        two_hours_ago = time.time() - 7200
        aged: set[str] = set()
        for archive in self.archive_dir.glob("*.gz"):
            with gzip.open(archive, "rt", encoding="utf-8") as handle:
                held = {json.loads(line).get("event_id") for line in handle if line.strip()}
            if held & {"ordered-0", "ordered-1"}:
                os.utime(archive, (two_hours_ago, two_hours_ago))
                aged |= held
        self.assertTrue({"ordered-0", "ordered-1"} <= aged)

        rows = common.recent_logical_activity(
            self.log_path, not_before=time.time() - 3600
        )
        seen = [entry.get("event_id") for entry, _source, _line in rows]
        self.assertEqual(seen, [event_id for event_id in ids if event_id not in aged])

    def test_recent_event_lookup_rejects_archive_not_matching_its_name(self):
        self._rotate_into_archives(
            [{"event_id": "event-a"}, {"event_id": "event-b"}]
        )
        archive = sorted(self.archive_dir.glob("*.gz"))[0]
        self._write_gz(archive, [{"event_id": "event-a", "message": "forged"}])
        with self.assertRaisesRegex(RuntimeError, "basename digest mismatch"):
            self._recent_digests({"event-a"}, not_before=0)

    def test_recover_outbox_with_ts_skips_full_history_validation(self):
        sys.path.append(str(common.ROOT / "scripts"))
        import ai_status

        now = common.utc_now()
        rotated = {"ts": now, "agent": "Orchestrator", "event_id": "outbox-rotated", "type": "t"}
        pending = {"ts": now, "agent": "Orchestrator", "event_id": "outbox-pending", "type": "t"}
        # A crash after appending `rotated`, then a rotation, left it archived
        # while the outbox still lists it.
        self._rotate_into_archives([rotated, {"event_id": "after-crash"}])
        self.assertNotIn(b"outbox-rotated", self.log_path.read_bytes())
        events = [rotated, pending]
        state = {
            "tasks": [],
            "status_activity_outbox": {
                "schema_version": 1,
                "transaction_id": "ai-status-tx-" + common._canonical_json_sha256(events),
                "events": events,
            },
        }
        saved = {
            name: getattr(ai_status, name)
            for name in ("STATUS_ROOT", "STATUS_FILE", "LOG_FILE")
        }
        env = {
            key: value
            for key, value in os.environ.items()
            if key
            not in (
                "PANTHEON_TASK_STATE_EVENT_LOG",
                "PANTHEON_CANONICAL_TASK_STATE_IDENTITY_JSON",
                "PANTHEON_TASK_STATE_STORE_MODE",
            )
        }
        env["PANTHEON_STATUS_ROOT"] = str(self.root)
        try:
            ai_status.STATUS_ROOT = self.root
            ai_status.STATUS_FILE = self.root / "ai-status.json"
            ai_status.LOG_FILE = self.log_path
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
                ai_status,
                "validated_activity_event_digests_unlocked",
                side_effect=AssertionError("full history validation was used"),
            ):
                self.assertTrue(ai_status.recover_status_activity_outbox(state))
        finally:
            for name, value in saved.items():
                setattr(ai_status, name, value)

        self.assertIsNone(state["status_activity_outbox"])
        counts: dict[str, int] = {}
        for entry, _source, _line in common.stream_logical_activity(self.log_path):
            event_id = str(entry.get("event_id") or "")
            counts[event_id] = counts.get(event_id, 0) + 1
        self.assertEqual(counts.get("outbox-rotated"), 1)
        self.assertEqual(counts.get("outbox-pending"), 1)

    def test_lineage_and_recent_activity_reject_symlinked_archive_parent_and_leaf(self):
        self._rotate_into_archives([{"event_id": f"sym-{i}"} for i in range(4)])
        archives = sorted(self.archive_dir.glob("*.gz"))
        self.assertGreaterEqual(len(archives), 2)

        leaf = archives[-1]
        moved_leaf = self.root / "external-leaf.gz"
        leaf.rename(moved_leaf)
        os.symlink(moved_leaf, leaf)
        try:
            with self.assertRaisesRegex(RuntimeError, "symlink"):
                common._load_activity_rotation_lineage_unlocked(self.log_path, validate_archives=True)
            with self.assertRaisesRegex(RuntimeError, "symlink"):
                self._recent_digests({"sym-0"}, not_before=0)
        finally:
            leaf.unlink()
            moved_leaf.rename(leaf)

        real_dir = self.root / "real-archives"
        self.archive_dir.rename(real_dir)
        os.symlink(real_dir, self.archive_dir)
        try:
            with self.assertRaisesRegex(RuntimeError, "symlink"):
                common._load_activity_rotation_lineage_unlocked(self.log_path, validate_archives=True)
            with self.assertRaisesRegex(RuntimeError, "symlink"):
                self._recent_digests({"sym-0"}, not_before=0)
        finally:
            self.archive_dir.unlink()
            real_dir.rename(self.archive_dir)

    def test_lineage_fails_closed_on_missing_registered_archive(self):
        self._rotate_into_archives([{"event_id": f"miss-{i}"} for i in range(4)])
        archives = sorted(self.archive_dir.glob("*.gz"))
        self.assertGreaterEqual(len(archives), 2)
        archives[-1].unlink()
        with self.assertRaisesRegex(RuntimeError, "missing"):
            common._load_activity_rotation_lineage_unlocked(self.log_path, validate_archives=True)

    def test_recent_activity_scans_unregistered_legacy_archives_and_multi_archive_digests(self):
        self._rotate_into_archives([{"event_id": f"multi-{i}"} for i in range(6)])
        legacy_archive = self.archive_dir / f"{self.log_path.name}-20261201T000000Z.gz"
        self._write_gz(
            legacy_archive,
            [{"event_id": "legacy-unregistered", "ts": "2026-12-13T00:00:00Z"}],
        )
        digests = self._recent_digests(
            {"multi-0", "multi-3", "multi-5", "legacy-unregistered"},
            not_before=0,
        )
        self.assertEqual(
            set(digests),
            {"multi-0", "multi-3", "multi-5", "legacy-unregistered"},
        )
        for digest in digests.values():
            self.assertEqual(len(digest), 64)
            self.assertTrue(all(ch in "0123456789abcdef" for ch in digest))

    def test_validated_activity_rotation_resolution_row_validates_cleanly(self):
        payload = common._canonical_json_line({"event_id": "res-1", "ts": "2026-12-01T00:00:00Z", "type": "t"})
        gz_bytes = gzip.compress(payload, 1, mtime=0)
        payload_sha = common._sha256_bytes(payload)
        gz_sha = common._sha256_bytes(gz_bytes)
        archive_rel = f"{common.ACTIVITY_LOG_ARCHIVE_SUBDIR}/{self.log_path.name}-{payload_sha}.gz"
        archive_path = self.root / archive_rel
        archive_path.parent.mkdir(parents=True, exist_ok=True)
        archive_path.write_bytes(gz_bytes)
        sup_rel = f"{common.ACTIVITY_LOG_ARCHIVE_SUBDIR}/{self.log_path.name}-2026-12-01T0000Z.gz"
        sup_path = self.root / sup_rel
        sup_path.write_bytes(gz_bytes)

        empty_sha = common._sha256_bytes(b"")
        seed = {
            "schema_version": 1,
            "log_name": self.log_path.name,
            "source_sha256": payload_sha,
            "archive_sha256": payload_sha,
            "tail_sha256": empty_sha,
            "archive_relative_path": archive_rel,
        }
        intent_payload = dict(seed, transaction_id="activity-rotation-" + common._canonical_json_sha256(seed))
        prev_sha = hashlib.sha256().hexdigest()
        row = {
            "record_type": common.ACTIVITY_ROTATION_RESOLUTION_RECORD_TYPE,
            "schema_version": common.ACTIVITY_LOG_ROTATION_SCHEMA_VERSION,
            "resolution_type": common.ACTIVITY_ROTATION_RESOLUTION_TYPE_SUPERSEDED,
            "log_name": self.log_path.name,
            "sequence": 1,
            "resolution_id": "",
            "previous_resolutions_sha256": prev_sha,
            "resolved_transaction_id": intent_payload["transaction_id"],
            "intent_schema_version": 1,
            "intent_sha256": common._canonical_json_sha256(intent_payload),
            "intent_payload": intent_payload,
            "archive_relative_path": archive_rel,
            "archive_gzip_sha256": gz_sha,
            "archive_payload_sha256": payload_sha,
            "archive_byte_count": len(payload),
            "archive_line_count": 1,
            "stage_tail_sha256": empty_sha,
            "stage_tail_byte_count": 0,
            "stage_tail_line_count": 0,
            "source_sha256": payload_sha,
            "source_byte_count": len(payload),
            "source_line_count": 1,
            "superseding_relative_path": sup_rel,
            "superseding_gzip_sha256": gz_sha,
            "superseding_payload_sha256": payload_sha,
            "superseding_byte_count": len(payload),
            "superseding_line_count": 1,
            "post_intent_suffix_sha256": empty_sha,
            "post_intent_suffix_byte_count": 0,
            "post_intent_suffix_line_count": 0,
            "active_sha256": empty_sha,
            "active_byte_count": 0,
            "active_line_count": 0,
            "retained_overlap_sha256": empty_sha,
            "retained_overlap_byte_count": 0,
            "retained_overlap_line_count": 0,
            "post_rotation_suffix_sha256": empty_sha,
            "post_rotation_suffix_byte_count": 0,
            "post_rotation_suffix_line_count": 0,
            "inventory_sha256": empty_sha,
            "writer_guard_attestation": "test-guard",
            "preserved_relative_dir": "preserved",
        }
        row["resolution_id"] = common.activity_rotation_resolution_id(row)
        validated = common._validated_activity_rotation_resolution_row(
            self.log_path,
            row,
            expected_sequence=1,
            previous_resolutions_sha256=prev_sha,
            validate_archives=True,
        )
        self.assertEqual(validated.resolve(), archive_path.resolve())

    def test_sqlite_snapshot_is_unlinked_during_all_lifecycle_events(self):
        # Prepare a valid file
        f1 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T0358Z.gz"
        self._write_gz(f1, [{"message": "line 1"}, {"message": "line 2"}])

        created_paths: list[str] = []
        connections: list[sqlite3.Connection] = []
        original_tempfile = common.tempfile.NamedTemporaryFile
        original_open_snapshot = common._open_ephemeral_activity_snapshot_database

        def tracking_tempfile(*args, **kwargs):
            handle = original_tempfile(*args, **kwargs)
            if str(kwargs.get("prefix") or "").startswith(
                "pantheon-activity-snapshot-"
            ):
                created_paths.append(handle.name)
            return handle

        def tracking_open_snapshot() -> sqlite3.Connection:
            connection = original_open_snapshot()
            connections.append(connection)
            return connection

        def assert_all_snapshots_unlinked() -> None:
            self.assertTrue(created_paths)
            self.assertTrue(all(not os.path.exists(path) for path in created_paths))

        def assert_connection_closed(connection: sqlite3.Connection) -> None:
            with self.assertRaises(sqlite3.ProgrammingError):
                connection.execute("SELECT 1")

        with (
            mock.patch.object(
                common.tempfile,
                "NamedTemporaryFile",
                side_effect=tracking_tempfile,
            ),
            mock.patch.object(
                common,
                "_open_ephemeral_activity_snapshot_database",
                side_effect=tracking_open_snapshot,
            ),
        ):
            # Case 1: success. The live SQLite connection retains the disk
            # allocation, but its pathname is already gone before first yield.
            gen = common.stream_logical_activity(self.log_path)
            next(gen)
            assert_all_snapshots_unlinked()
            self.assertEqual(connections[-1].execute("SELECT 1").fetchone(), (1,))
            success_connection = connections[-1]
            list(gen)
            assert_all_snapshots_unlinked()
            assert_connection_closed(success_connection)

            # Case 2: validation failure.
            self._write_gz(
                f1,
                [
                    {"event_id": "ev1", "message": "msg"},
                    {"event_id": "ev1", "message": "msg"},
                ],
            )
            gen = common.stream_logical_activity(self.log_path)
            with self.assertRaisesRegex(RuntimeError, "duplicate activity event_id"):
                next(gen)
            assert_all_snapshots_unlinked()
            assert_connection_closed(connections[-1])

            # Case 3: explicit generator close.
            self._write_gz(f1, [{"message": "line 1"}, {"message": "line 2"}])
            gen = common.stream_logical_activity(self.log_path)
            next(gen)
            assert_all_snapshots_unlinked()
            explicit_close_connection = connections[-1]
            gen.close()
            assert_all_snapshots_unlinked()
            assert_connection_closed(explicit_close_connection)

            # Case 4: a consumer exception followed by explicit close.
            gen = common.stream_logical_activity(self.log_path)
            consumer_exception_connection: sqlite3.Connection | None = None
            with self.assertRaisesRegex(RuntimeError, "consumer failed"):
                try:
                    next(gen)
                    consumer_exception_connection = connections[-1]
                    raise RuntimeError("consumer failed")
                finally:
                    gen.close()
            assert_all_snapshots_unlinked()
            self.assertIsNotNone(consumer_exception_connection)
            assert_connection_closed(consumer_exception_connection)

    def test_deliberate_break_occurs_after_full_validation_and_explicit_close(self):
        self._write_active(self._make_entries(0, 3))
        real_final_validation = common._assert_activity_sources_stable_unlocked

        with mock.patch.object(
            common,
            "_assert_activity_sources_stable_unlocked",
            wraps=real_final_validation,
        ) as final_validation:
            stream = common.stream_logical_activity(self.log_path)
            observed = []
            for entry, _source, _line_number in stream:
                observed.append(entry["event_id"])
                break

            self.assertEqual(observed, ["event-0"])
            final_validation.assert_called_once()
            stream.close()

    def test_validation_complete_event_lookup_omits_unrequested_payloads(self):
        entries = [
            {"event_id": "index-one", "message": "one"},
            {"event_id": "index-two", "message": "two"},
            {"message": "no event id"},
        ]
        self._write_active(entries)

        with (
            common.activity_audit_lock_file(self.log_path, shared=True),
            mock.patch.object(
                common,
                "_build_logical_activity_snapshot_unlocked",
                wraps=common._build_logical_activity_snapshot_unlocked,
            ) as build_snapshot,
        ):
            event_index = common.validated_activity_event_digests_unlocked(
                self.log_path,
                {"index-two", "missing"},
            )

        self.assertEqual(
            {
                "index-two": common._canonical_json_sha256(entries[1]),
            },
            event_index,
        )
        build_snapshot.assert_called_once_with(
            self.log_path,
            capture_logical_entries=False,
        )

    def test_validation_complete_event_lookup_rejects_noncanonical_request(self):
        for event_id in (" index-two", "index-two ", " index-two ", 2):
            with (
                self.subTest(event_id=event_id),
                mock.patch.object(
                    common,
                    "_build_logical_activity_snapshot_unlocked",
                ) as build_snapshot,
            ):
                with self.assertRaisesRegex(
                    RuntimeError,
                    "requested activity event_id is not canonical",
                ):
                    common.validated_activity_event_digests_unlocked(
                        self.log_path,
                        [event_id],
                    )
                build_snapshot.assert_not_called()

    def test_task_scoped_stream_omits_unrelated_payloads_and_keeps_all_metadata(self):
        target_task = "TARGET-TASK-001"
        unrelated_sentinel = "UNRELATED-LARGE-PAYLOAD-" + ("X" * 2048)

        # Spread 15 target events across two rotated archives and the active tail
        # (exceeding any small recent-event window) interleaved with unrelated tasks
        # and rows lacking task_id.
        batch1 = [
            {
                "event_id": f"other-a-{idx}",
                "task_id": f"OTHER-{idx % 4}",
                "message": unrelated_sentinel,
            }
            for idx in range(40)
        ] + [
            {
                "event_id": f"target-{idx}",
                "task_id": target_task,
                "message": f"target event {idx}",
            }
            for idx in range(5)
        ] + [{"event_id": "no-task-a", "message": unrelated_sentinel}]
        batch2 = [
            {
                "event_id": f"other-b-{idx}",
                "task_id": f"OTHER-B-{idx % 3}",
                "message": unrelated_sentinel,
            }
            for idx in range(40)
        ] + [
            {
                "event_id": f"target-{idx}",
                "task_id": f" {target_task} " if idx == 7 else target_task,
                "message": f"target event {idx}",
            }
            for idx in range(5, 10)
        ]
        active_batch = [
            {
                "event_id": f"other-c-{idx}",
                "task_id": "OTHER-ACTIVE",
                "message": unrelated_sentinel,
            }
            for idx in range(40)
        ] + [
            {
                "event_id": f"target-{idx}",
                "task_id": target_task,
                "message": f"target event {idx}",
            }
            for idx in range(10, 15)
        ]

        self._append_and_rotate(batch1)
        self._append_and_rotate(batch2)
        self._append_active(active_batch)

        total_events = len(batch1) + len(batch2) + len(active_batch)
        inspected: list[dict[str, object]] = []
        created_paths: list[str] = []
        original_replay = common._replay_logical_activity_snapshot
        original_tempfile = common.tempfile.NamedTemporaryFile

        def tracking_tempfile(*args, **kwargs):
            handle = original_tempfile(*args, **kwargs)
            if str(kwargs.get("prefix") or "").startswith(
                "pantheon-activity-snapshot-"
            ):
                created_paths.append(handle.name)
            return handle

        def inspecting_replay(conn, on_collapse):
            logical_rows = conn.execute(
                "SELECT payload FROM logical_entries ORDER BY sequence"
            ).fetchall()
            seen_count = conn.execute("SELECT COUNT(*) FROM seen_events").fetchone()[0]
            source_count = conn.execute(
                "SELECT COUNT(*) FROM source_events"
            ).fetchone()[0]
            page_count = conn.execute("PRAGMA page_count").fetchone()[0]
            page_size = conn.execute("PRAGMA page_size").fetchone()[0]
            inspected.append(
                {
                    "conn": conn,
                    "logical_payloads": [row[0] for row in logical_rows],
                    "seen_count": seen_count,
                    "source_count": source_count,
                    "db_bytes": page_count * page_size,
                    "paths_unlinked": all(
                        not os.path.exists(path) for path in created_paths
                    ),
                }
            )
            yield from original_replay(conn, on_collapse)

        with (
            mock.patch.object(
                common.tempfile,
                "NamedTemporaryFile",
                side_effect=tracking_tempfile,
            ),
            mock.patch.object(
                common,
                "_replay_logical_activity_snapshot",
                side_effect=inspecting_replay,
            ),
        ):
            full_rows = list(common.stream_logical_activity(self.log_path))
            scoped_rows = list(
                common.stream_logical_activity(self.log_path, task_id=target_task)
            )

        expected_rows = [
            row
            for row in full_rows
            if str(row[0].get("task_id") or "").strip() == target_task
        ]
        self.assertEqual(len(expected_rows), 15)
        self.assertEqual(scoped_rows, expected_rows)

        self.assertEqual(len(inspected), 2)
        full_info, scoped_info = inspected
        self.assertEqual(len(full_info["logical_payloads"]), total_events)
        self.assertEqual(len(scoped_info["logical_payloads"]), 15)
        self.assertEqual(scoped_info["seen_count"], total_events)
        self.assertEqual(scoped_info["source_count"], total_events)
        self.assertTrue(scoped_info["paths_unlinked"])
        self.assertTrue(all(not os.path.exists(path) for path in created_paths))
        self.assertLess(scoped_info["db_bytes"], full_info["db_bytes"])
        for payload in scoped_info["logical_payloads"]:
            self.assertNotIn("UNRELATED-LARGE-PAYLOAD", payload)
            self.assertNotIn("OTHER-", payload)
            self.assertNotIn("no-task-a", payload)

        with self.assertRaises(sqlite3.ProgrammingError):
            scoped_info["conn"].execute("SELECT 1")

    def test_task_scoped_stream_validates_all_unrelated_data_before_yielding(self):
        target_task = "TARGET-VALIDATE-001"
        cases = (
            ("bad_json_in_unrelated_active", "Bad JSON"),
            ("duplicate_json_key_in_unrelated_active", "duplicate JSON key is forbidden"),
            ("duplicate_event_id_within_unrelated_source", "duplicate activity event_id"),
            ("conflicting_event_id_across_unrelated_sources", "activity event_id payload mismatch"),
        )
        for case_name, expected_pattern in cases:
            with self.subTest(case=case_name), tempfile.TemporaryDirectory() as case_tmp:
                case_root = Path(case_tmp)
                case_log = case_root / "ai-activity-log.jsonl"
                with common.activity_audit_lock_file(case_log, shared=False):
                    common.append_activity_log_entries_unlocked(
                        case_log,
                        [
                            {
                                "event_id": "target-1",
                                "task_id": target_task,
                                "message": "valid target event in rotated archive",
                            },
                            {
                                "event_id": "unrelated-shared",
                                "task_id": "UNRELATED-001",
                                "message": "original unrelated payload",
                            },
                        ],
                    )
                    archive = common.rotate_activity_log_unlocked(
                        case_log,
                        max_bytes=1,
                    )
                self.assertIsNotNone(archive)

                if case_name == "bad_json_in_unrelated_active":
                    with case_log.open("ab") as handle:
                        handle.write(b'{"task_id":"UNRELATED-999","broken":\n')
                elif case_name == "duplicate_json_key_in_unrelated_active":
                    with case_log.open("ab") as handle:
                        handle.write(
                            b'{"event_id":"dup-key","task_id":"UNRELATED-999","a":1,"a":2}\n'
                        )
                elif case_name == "duplicate_event_id_within_unrelated_source":
                    with common.activity_audit_lock_file(case_log, shared=False):
                        common.append_activity_log_entries_unlocked(
                            case_log,
                            [
                                {
                                    "event_id": "unrelated-dup-local",
                                    "task_id": "UNRELATED-999",
                                    "message": "first",
                                },
                                {
                                    "event_id": "unrelated-dup-local",
                                    "task_id": "UNRELATED-999",
                                    "message": "second",
                                },
                            ],
                        )
                elif case_name == "conflicting_event_id_across_unrelated_sources":
                    with common.activity_audit_lock_file(case_log, shared=False):
                        common.append_activity_log_entries_unlocked(
                            case_log,
                            [
                                {
                                    "event_id": "unrelated-shared",
                                    "task_id": "UNRELATED-001",
                                    "message": "mutated unrelated payload",
                                }
                            ],
                        )

                yielded = []
                with self.assertRaisesRegex(RuntimeError, expected_pattern):
                    for row in common.stream_logical_activity(
                        case_log,
                        task_id=target_task,
                    ):
                        yielded.append(row)
                self.assertEqual(yielded, [])

    def test_task_scoped_stream_preserves_legacy_overlap_and_final_validation(self):
        target_task = "TARGET-OVERLAP-001"
        entries1 = [
            {
                "event_id": f"ov-{idx}",
                "task_id": target_task if idx in (10, 700, 1490) else "OTHER-OV",
                "message": f"msg-{idx}",
            }
            for idx in range(1500)
        ]
        entries2 = [
            {
                "event_id": f"ov-{idx}",
                "task_id": target_task if idx in (10, 700, 1490, 1900) else "OTHER-OV",
                "message": f"msg-{idx}",
            }
            for idx in range(500, 2000)
        ]
        f1 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T0358Z.gz"
        f2 = self.archive_dir / "ai-activity-log.jsonl-2026-07-16T1130Z.gz"
        self._write_gz(f1, entries1)
        self._write_gz(f2, entries2)

        full_collapses: list[tuple[str | None, str, int, int, str]] = []
        scoped_collapses: list[tuple[str | None, str, int, int, str]] = []

        full_rows = [
            row
            for row in common.stream_logical_activity(
                self.log_path,
                on_collapse=lambda prev, nxt, lines, nbytes, digest: full_collapses.append(
                    (str(prev) if prev else None, str(nxt), lines, nbytes, digest)
                ),
            )
            if str(row[0].get("task_id") or "").strip() == target_task
        ]

        real_final_validation = common._assert_activity_sources_stable_unlocked
        with mock.patch.object(
            common,
            "_assert_activity_sources_stable_unlocked",
            wraps=real_final_validation,
        ) as final_validation:
            stream = common.stream_logical_activity(
                self.log_path,
                on_collapse=lambda prev, nxt, lines, nbytes, digest: scoped_collapses.append(
                    (str(prev) if prev else None, str(nxt), lines, nbytes, digest)
                ),
                task_id=target_task,
            )
            first_row = next(stream)
            final_validation.assert_called_once()
            scoped_rows = [first_row, *list(stream)]

        self.assertEqual(scoped_rows, full_rows)
        self.assertEqual(
            [entry["event_id"] for entry, _src, _ln in scoped_rows],
            ["ov-10", "ov-700", "ov-1490", "ov-1900"],
        )
        self.assertEqual(scoped_collapses, full_collapses)

        # Invalid 999-line overlap on unrelated data must still fail closed.
        self._write_gz(f2, entries2[1:])
        with self.assertRaisesRegex(RuntimeError, "Invalid overlap length 999"):
            list(common.stream_logical_activity(self.log_path, task_id=target_task))

    def test_task_scoped_stream_rejects_noncanonical_task_id_and_invalid_args(self):
        self._write_active([{"event_id": "e1", "task_id": "T1", "message": "ok"}])
        for bad_task_id in ("", " T1", "T1 ", " T1 ", 42):
            with (
                self.subTest(task_id=bad_task_id),
                mock.patch.object(
                    common,
                    "_build_logical_activity_snapshot_unlocked",
                ) as build_snapshot,
            ):
                with self.assertRaisesRegex(
                    RuntimeError,
                    "requested activity task_id is not canonical",
                ):
                    list(
                        common.stream_logical_activity(
                            self.log_path,
                            task_id=bad_task_id,  # type: ignore[arg-type]
                        )
                    )
                build_snapshot.assert_not_called()

        with common.activity_audit_lock_file(self.log_path, shared=True):
            with self.assertRaisesRegex(
                RuntimeError,
                "task-scoped activity snapshot query is invalid",
            ):
                common._build_logical_activity_snapshot_unlocked(
                    self.log_path,
                    capture_logical_entries=False,
                    task_id="T1",
                )
            with self.assertRaisesRegex(
                RuntimeError,
                "task-scoped activity snapshot query is invalid",
            ):
                common._build_logical_activity_snapshot_unlocked(
                    self.log_path,
                    capture_logical_entries=False,
                    recent_task_id="T1",
                    recent_limit=5,
                    task_id="T1",
                )


class CanonicalCommitSubjectPrefixTests(unittest.TestCase):
    """OPS-COMMIT-IDENTITY-001: one bounded-prefix rule for CI and `done`.

    A merged PR5639-style task carried a 92-char generated task_id. CI's
    bounded-subject helper (`bound_commit_subject`) and canonical `done`'s
    subject check disagreed about whether the literal full id had to appear
    in the subject, because each had its own idea of what a "bounded"
    subject looked like. `canonical_commit_subject_prefix` is now the single
    source of truth both consult.
    """

    SHORT_ID = "REG-002"
    LONG_ID = (
        "INTEGRATION-UNBLOCK-GOV-APPROVAL-AUTHORITY-PREREQUISITE-001-"
        "MERGE-STATE-BLOCKED-B14932FE23E9"
    )

    def test_short_task_id_prefix_is_returned_unchanged(self):
        self.assertGreater(72, len(self.SHORT_ID) + 2 + 10)
        self.assertEqual(
            common.canonical_commit_subject_prefix(self.SHORT_ID),
            self.SHORT_ID,
        )

    def test_long_task_id_is_compacted_deterministically(self):
        self.assertGreater(len(self.LONG_ID), 72)
        prefix = common.canonical_commit_subject_prefix(self.LONG_ID)
        self.assertLessEqual(len(prefix), 35)
        self.assertTrue(self.LONG_ID.startswith(prefix))
        # Deterministic: repeated calls agree, so a validator and a subject
        # generator derive the identical bounded prefix independently.
        self.assertEqual(prefix, common.canonical_commit_subject_prefix(self.LONG_ID))

    def test_matches_bound_commit_subject_prefix_for_short_and_long_ids(self):
        for task_id in (self.SHORT_ID, self.LONG_ID):
            with self.subTest(task_id=task_id):
                expected_prefix = common.canonical_commit_subject_prefix(task_id)
                subject = common.bound_commit_subject(task_id, "repair merge state")
                actual_prefix = subject.split(":", 1)[0]
                self.assertEqual(actual_prefix, expected_prefix)
                self.assertLessEqual(len(subject), 72)

    def test_empty_task_id_normalizes_to_task_placeholder(self):
        self.assertEqual(common.canonical_commit_subject_prefix(""), "TASK")
        self.assertEqual(common.canonical_commit_subject_prefix(None), "TASK")


class CommitSubjectPrefixVariantsTests(unittest.TestCase):
    """OPS-COMMIT-IDENTITY-001: a validator without the description must
    accept either prefix `bound_commit_subject` can actually emit.

    `bound_commit_subject` only compacts a task_id's prefix as a last
    resort -- it first tries the full, uncompacted normalized task_id and
    only falls back to the compacted form when the *actual* description is
    long enough that the literal candidate still exceeds 72 chars. That
    means the same 61-char task_id produces an uncompacted 61-char prefix
    when paired with a short description ("fix") and a compacted 35-char
    prefix when paired with a longer one. `canonical_commit_subject_prefix`
    alone assumed compaction was forced once the id crossed ~60 chars
    regardless of the actual description, so a genuine formatter-emitted
    subject with a short description could fail a validator that only
    compared against that single "expected" value.
    """

    BOUNDARY_ID = "A" * 61

    def test_short_description_keeps_full_uncompacted_prefix(self):
        subject = common.bound_commit_subject(self.BOUNDARY_ID, "fix")
        actual_prefix = subject.split(":", 1)[0]
        self.assertEqual(actual_prefix, self.BOUNDARY_ID)
        self.assertLessEqual(len(subject), 72)

        full_prefix, compacted_prefix = common.commit_subject_prefix_variants(
            self.BOUNDARY_ID
        )
        self.assertEqual(full_prefix, self.BOUNDARY_ID)
        self.assertNotEqual(compacted_prefix, actual_prefix)
        self.assertIn(actual_prefix, (full_prefix, compacted_prefix))

    def test_longer_description_forces_compacted_prefix(self):
        subject = common.bound_commit_subject(
            self.BOUNDARY_ID, "implement a much longer description here"
        )
        actual_prefix = subject.split(":", 1)[0]
        full_prefix, compacted_prefix = common.commit_subject_prefix_variants(
            self.BOUNDARY_ID
        )
        self.assertEqual(actual_prefix, compacted_prefix)
        self.assertIn(actual_prefix, (full_prefix, compacted_prefix))

    def test_short_task_id_full_and_compacted_prefix_coincide(self):
        full_prefix, compacted_prefix = common.commit_subject_prefix_variants(
            "REG-002"
        )
        self.assertEqual(full_prefix, "REG-002")
        self.assertEqual(compacted_prefix, "REG-002")


class TestWriteStatusPrecondition(unittest.TestCase):
    def test_write_status_rejects_empty_canonical_events(self):
        with tempfile.TemporaryDirectory(prefix="test-write-status-empty-") as temp_dir:
            root = Path(temp_dir)
            status_root = root / "coord"
            status_root.mkdir(parents=True)
            status_file = status_root / "ai-status.json"
            event_log = root / "runtime" / "task-state" / "events.jsonl"
            event_log.parent.mkdir(parents=True)
            event_log.touch()

            config = {
                "paths": {
                    "status_file": str(status_file),
                    "state_file": str(status_root / ".orchestrator" / "worker-runtime" / "state.json"),
                },
                "task_state_store": {
                    "mode": "authoritative",
                    "event_log": str(event_log),
                },
            }
            with self.assertRaisesRegex(RuntimeError, "runtime mutation requires existing canonical events"):
                common.write_status(config, {"tasks": []}, source="test-empty")

    def test_write_status_succeeds_when_canonical_events_exist(self):
        from rewrite import task_state_store

        with tempfile.TemporaryDirectory(prefix="test-write-status-ok-") as temp_dir:
            root = Path(temp_dir)
            status_root = root / "coord"
            status_root.mkdir(parents=True)
            status_file = status_root / "ai-status.json"
            event_log = root / "runtime" / "task-state" / "events.jsonl"
            event_log.parent.mkdir(parents=True)

            task_state_store.append_state_commit(
                event_log, {"tasks": [{"id": "TASK-1", "status": "in_progress"}]}, source="genesis-bootstrap"
            )

            config = {
                "paths": {
                    "status_file": str(status_file),
                    "state_file": str(status_root / ".orchestrator" / "worker-runtime" / "state.json"),
                },
                "task_state_store": {
                    "mode": "authoritative",
                    "event_log": str(event_log),
                },
            }
            payload = {"tasks": [{"id": "TASK-1", "status": "done"}]}
            common.write_status(config, payload, source="test-update")
            self.assertEqual(json.loads(status_file.read_text()), payload)
            snapshot = task_state_store.load_snapshot(event_log)
            self.assertEqual(snapshot["event_count"], 2)
            self.assertEqual(snapshot["state"], payload)


class ReviewBridgePolicyValidationTests(unittest.TestCase):
    def test_valid_taskstore_only_mode(self) -> None:
        config = {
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
        bridge_required, checks = common.validate_review_bridge_policy(config)
        self.assertFalse(bridge_required)
        self.assertEqual(
            checks,
            ("Commit trailers", "Runtime mirror guard", "Smoke acceptance"),
        )
        self.assertFalse(common.github_review_bridge_required(config))

    def test_valid_external_bridge_mode(self) -> None:
        config = {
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
        bridge_required, checks = common.validate_review_bridge_policy(config)
        self.assertTrue(bridge_required)
        self.assertEqual(
            checks,
            (
                "Commit trailers",
                "Runtime mirror guard",
                "Smoke acceptance",
                "Pantheon canonical review gate",
            ),
        )
        self.assertTrue(common.github_review_bridge_required(config))

    def test_contradictory_false_mode_with_canonical_gate_fails(self) -> None:
        config = {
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
        with self.assertRaisesRegex(
            ValueError,
            "contradictory review bridge policy: github_review_bridge_required is false, but 'Pantheon canonical review gate' is declared",
        ):
            common.validate_review_bridge_policy(config)

        with self.assertRaisesRegex(ValueError, "contradictory review bridge policy"):
            common.github_review_bridge_required(config)

    def test_contradictory_true_mode_without_canonical_gate_fails(self) -> None:
        config = {
            "review_gate": {"github_review_bridge_required": True},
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
        with self.assertRaisesRegex(
            ValueError,
            "contradictory review bridge policy: github_review_bridge_required is true, but 'Pantheon canonical review gate' is missing",
        ):
            common.validate_review_bridge_policy(config)

        with self.assertRaisesRegex(ValueError, "contradictory review bridge policy"):
            common.github_review_bridge_required(config)

    def test_missing_or_malformed_review_gate_fails(self) -> None:
        with self.assertRaisesRegex(ValueError, "review_gate configuration is required"):
            common.validate_review_bridge_policy({"branch_workflow": {"task_pr": {"required_status_checks": []}}})

        with self.assertRaisesRegex(ValueError, "review_gate.github_review_bridge_required is required"):
            common.validate_review_bridge_policy({
                "review_gate": {},
                "branch_workflow": {"task_pr": {"required_status_checks": []}},
            })

        with self.assertRaisesRegex(ValueError, "review_gate.github_review_bridge_required must be a boolean"):
            common.validate_review_bridge_policy({
                "review_gate": {"github_review_bridge_required": "false"},
                "branch_workflow": {"task_pr": {"required_status_checks": []}},
            })

    def test_missing_or_malformed_branch_workflow_fails(self) -> None:
        with self.assertRaisesRegex(ValueError, "branch_workflow configuration is required"):
            common.validate_review_bridge_policy({"review_gate": {"github_review_bridge_required": False}})

        with self.assertRaisesRegex(ValueError, "branch_workflow.task_pr configuration is required"):
            common.validate_review_bridge_policy({
                "review_gate": {"github_review_bridge_required": False},
                "branch_workflow": {},
            })

        with self.assertRaisesRegex(ValueError, "branch_workflow.task_pr.required_status_checks is required"):
            common.validate_review_bridge_policy({
                "review_gate": {"github_review_bridge_required": False},
                "branch_workflow": {"task_pr": {}},
            })

    def test_duplicate_or_empty_checks_fail(self) -> None:
        with self.assertRaisesRegex(ValueError, "duplicate check"):
            common.validate_review_bridge_policy({
                "review_gate": {"github_review_bridge_required": False},
                "branch_workflow": {
                    "task_pr": {
                        "required_status_checks": [
                            "Commit trailers",
                            "Commit trailers",
                        ]
                    }
                },
            })

        with self.assertRaisesRegex(ValueError, "items must be non-empty strings"):
            common.validate_review_bridge_policy({
                "review_gate": {"github_review_bridge_required": False},
                "branch_workflow": {
                    "task_pr": {
                        "required_status_checks": [
                            "Commit trailers",
                            "  ",
                        ]
                    }
                },
            })

    def test_load_config_rejects_contradictory_policy(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "config.json"
            cfg_path.write_text(
                json.dumps({
                    "review_gate": {"github_review_bridge_required": False},
                    "branch_workflow": {
                        "task_pr": {
                            "required_status_checks": [
                                "Commit trailers",
                                "Pantheon canonical review gate",
                            ]
                        }
                    },
                }),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "contradictory review bridge policy"):
                common.load_config(cfg_path)

    def test_validate_review_bridge_policy_rejects_empty_and_non_dict(self) -> None:
        with self.assertRaisesRegex(ValueError, "config must be a mapping"):
            common.validate_review_bridge_policy(None)  # type: ignore[arg-type]
        with self.assertRaisesRegex(ValueError, "config must be a mapping"):
            common.validate_review_bridge_policy("not a mapping")  # type: ignore[arg-type]
        with self.assertRaisesRegex(ValueError, "review_gate configuration is required and must be a mapping"):
            common.validate_review_bridge_policy({})

    def test_load_config_rejects_empty_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "config.json"
            cfg_path.write_text(json.dumps({}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "review_gate configuration is required and must be a mapping"):
                common.load_config(cfg_path)

    def test_load_config_rejects_missing_or_malformed_sections(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "config.json"
            # Missing review_gate
            cfg_path.write_text(
                json.dumps({"branch_workflow": {"task_pr": {"required_status_checks": ["Commit trailers"]}}}),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "review_gate configuration is required"):
                common.load_config(cfg_path)

            # Missing branch_workflow
            cfg_path.write_text(
                json.dumps({"review_gate": {"github_review_bridge_required": False}}),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "branch_workflow configuration is required"):
                common.load_config(cfg_path)

            # Malformed review_gate section (not a mapping)
            cfg_path.write_text(
                json.dumps({
                    "review_gate": "invalid",
                    "branch_workflow": {"task_pr": {"required_status_checks": ["Commit trailers"]}},
                }),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "review_gate configuration is required and must be a mapping"):
                common.load_config(cfg_path)

            # Malformed branch_workflow section (not a mapping)
            cfg_path.write_text(
                json.dumps({
                    "review_gate": {"github_review_bridge_required": False},
                    "branch_workflow": 12345,
                }),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "branch_workflow configuration is required and must be a mapping"):
                common.load_config(cfg_path)

    def test_github_review_identity_accepts_shared_independent_or_missing_and_rejects_others(
        self,
    ) -> None:
        base_branch_workflow = {
            "task_pr": {
                "required_status_checks": [
                    "Commit trailers",
                    "Runtime mirror guard",
                    "Smoke acceptance",
                    "Pantheon canonical review gate",
                ]
            }
        }

        missing_identity_cfg = {
            "review_gate": {"github_review_bridge_required": True},
            "branch_workflow": base_branch_workflow,
        }
        self.assertEqual(common.github_review_identity(missing_identity_cfg), "independent")
        self.assertEqual(common.github_review_identity({}), "independent")
        bridge_required, _ = common.validate_review_bridge_policy(missing_identity_cfg)
        self.assertTrue(bridge_required)

        for valid_identity in ("independent", "shared"):
            with self.subTest(identity=valid_identity):
                cfg = {
                    "review_gate": {
                        "github_review_bridge_required": True,
                        "github_review_identity": valid_identity,
                    },
                    "branch_workflow": base_branch_workflow,
                }
                self.assertEqual(common.github_review_identity(cfg), valid_identity)
                bridge_required, _ = common.validate_review_bridge_policy(cfg)
                self.assertTrue(bridge_required)

        for invalid_identity in (None, "", "SHARED", "bot", True, False, 123, ["shared"], {"mode": "shared"}):
            with self.subTest(invalid_identity=invalid_identity):
                cfg = {
                    "review_gate": {
                        "github_review_bridge_required": True,
                        "github_review_identity": invalid_identity,
                    },
                    "branch_workflow": base_branch_workflow,
                }
                with self.assertRaisesRegex(
                    ValueError,
                    "review_gate.github_review_identity must be 'shared' or 'independent'",
                ):
                    common.github_review_identity(cfg)
                with self.assertRaisesRegex(
                    ValueError,
                    "review_gate.github_review_identity must be 'shared' or 'independent'",
                ):
                    common.validate_review_bridge_policy(cfg)


class RunCommandStdinIsolationTests(unittest.TestCase):
    def test_run_command_defaults_to_devnull_stdin(self) -> None:
        proc = common.run_command(
            [sys.executable, "-c", "import sys; print(repr(sys.stdin.read()))"]
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "''")

    def test_run_command_closes_inherited_stdin_when_parent_has_open_pipe(self) -> None:
        pipe_r, pipe_w = os.pipe()
        saved_stdin = os.dup(0)
        try:
            os.dup2(pipe_r, 0)
            proc = common.run_command(
                [sys.executable, "-c", "import sys; print(repr(sys.stdin.read()))"],
                timeout=1.0,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout.strip(), "''")
        finally:
            os.dup2(saved_stdin, 0)
            os.close(saved_stdin)
            os.close(pipe_r)
            os.close(pipe_w)

    def test_run_command_supports_explicit_input(self) -> None:
        proc = common.run_command(
            [sys.executable, "-c", "import sys; print(sys.stdin.read().upper())"],
            input="hello world",
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "HELLO WORLD")

    def test_run_command_supports_explicit_stdin(self) -> None:
        with tempfile.NamedTemporaryFile("w+", encoding="utf-8") as tf:
            tf.write("custom input")
            tf.flush()
            tf.seek(0)
            proc = common.run_command(
                [sys.executable, "-c", "import sys; print(sys.stdin.read())"],
                stdin=tf,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout.strip(), "custom input")


if __name__ == "__main__":
    unittest.main()


class CanonicalStatusPathsFenceTests(unittest.TestCase):
    """A promotion fence (directory, or FIFO from older promotions) at a retired
    ``.orchestrator/{state,approval-queue}.json`` path must never nominate the
    legacy layout: every later open() on it would fail or block forever."""

    def test_retired_path_fences_never_nominate_the_legacy_layout(self) -> None:
        with tempfile.TemporaryDirectory(prefix="status-paths-fence-") as temp_dir:
            status_root = Path(temp_dir).resolve()
            orch = status_root / ".orchestrator"
            modern = orch / "worker-runtime"
            modern.mkdir(parents=True)
            (modern / "state.json").write_text("{}", encoding="utf-8")
            (orch / "state.json").mkdir()
            os.mkfifo(str(orch / "approval-queue.json"), 0o600)

            rendered = common.canonical_status_paths({}, status_root, fill_defaults=True)
            self.assertEqual(rendered["state_file"], str(modern / "state.json"))
            self.assertEqual(rendered["approval_queue"], str(modern / "approval-queue.json"))

    def test_fences_without_modern_files_still_choose_the_modern_layout(self) -> None:
        with tempfile.TemporaryDirectory(prefix="status-paths-fence-") as temp_dir:
            status_root = Path(temp_dir).resolve()
            orch = status_root / ".orchestrator"
            orch.mkdir()
            (orch / "state.json").mkdir()
            os.mkfifo(str(orch / "approval-queue.json"), 0o600)

            rendered = common.canonical_status_paths({}, status_root, fill_defaults=True)
            self.assertEqual(rendered["state_file"], str(orch / "worker-runtime" / "state.json"))
            self.assertEqual(
                rendered["approval_queue"], str(orch / "worker-runtime" / "approval-queue.json")
            )

    def test_real_legacy_files_still_win_while_modern_layout_is_absent(self) -> None:
        with tempfile.TemporaryDirectory(prefix="status-paths-fence-") as temp_dir:
            status_root = Path(temp_dir).resolve()
            orch = status_root / ".orchestrator"
            orch.mkdir()
            (orch / "state.json").write_text("{}", encoding="utf-8")
            (orch / "approval-queue.json").write_text("{}", encoding="utf-8")

            rendered = common.canonical_status_paths({}, status_root, fill_defaults=True)
            self.assertEqual(rendered["state_file"], str(orch / "state.json"))
            self.assertEqual(rendered["approval_queue"], str(orch / "approval-queue.json"))


class WorkerRunMatchesRecoveryReplacementTests(unittest.TestCase):
    def _base_runtime(self) -> dict[str, Any]:
        return {
            "queue": {
                "events": {
                    "evt-1": {
                        "status": "started",
                        "run_id": "run-retry-2",
                        "lease_owner": "run-retry-2",
                        "recovery_receipt_id": "rcpt-1",
                        "retry_parent_run_id": "run-retry-1",
                        "intent": {
                            "event_id": "evt-1",
                            "task_id": "TASK-1",
                            "task_generation": 1,
                            "recovery_receipt_id": "rcpt-1",
                        },
                    }
                }
            },
            "workers": {
                "run-old": {
                    "run_id": "run-old",
                    "task_id": "TASK-1",
                    "task_generation": 1,
                    "queue_event_id": "evt-1",
                    "recovery_receipt_id": "rcpt-1",
                    "status": "retry_queued",
                    "parent_run_id": None,
                },
                "run-retry-1": {
                    "run_id": "run-retry-1",
                    "task_id": "TASK-1",
                    "task_generation": 1,
                    "queue_event_id": "evt-1",
                    "recovery_receipt_id": "rcpt-1",
                    "status": "retry_queued",
                    "parent_run_id": "run-old",
                },
                "run-retry-2": {
                    "run_id": "run-retry-2",
                    "task_id": "TASK-1",
                    "task_generation": 1,
                    "queue_event_id": "evt-1",
                    "recovery_receipt_id": "rcpt-1",
                    "status": "running",
                    "parent_run_id": "run-retry-1",
                },
            },
        }

    def test_direct_match_and_multi_hop_retry_lineage(self) -> None:
        self.assertTrue(
            common.worker_run_matches_recovery_replacement(
                None,
                receipt_id="rcpt-1",
                task_id="TASK-1",
                task_generation=1,
                queue_event_id="evt-1",
                replacement_run_id="run-old",
                candidate_run_id="run-old",
            )
        )
        rt = self._base_runtime()
        self.assertTrue(
            common.worker_run_matches_recovery_replacement(
                rt,
                receipt_id="rcpt-1",
                task_id="TASK-1",
                task_generation=1,
                queue_event_id="evt-1",
                replacement_run_id="run-old",
                candidate_run_id="run-retry-2",
            )
        )
        # 1-hop approval lineage also succeeds
        rt["queue"]["events"]["evt-1"]["run_id"] = "run-retry-1"
        rt["queue"]["events"]["evt-1"]["lease_owner"] = "run-retry-1"
        rt["queue"]["events"]["evt-1"].pop("retry_parent_run_id")
        rt["queue"]["events"]["evt-1"]["approval_parent_run_id"] = "run-old"
        rt["workers"]["run-retry-1"]["status"] = "running"
        self.assertTrue(
            common.worker_run_matches_recovery_replacement(
                rt,
                receipt_id="rcpt-1",
                task_id="TASK-1",
                task_generation=1,
                queue_event_id="evt-1",
                replacement_run_id="run-old",
                candidate_run_id="run-retry-1",
            )
        )

    def test_rejects_unproven_and_corrupted_lineages(self) -> None:
        cases = []

        rt_no_parent = self._base_runtime()
        rt_no_parent["queue"]["events"]["evt-1"].pop("retry_parent_run_id")
        rt_no_parent["workers"]["run-retry-2"].pop("parent_run_id")
        cases.append(("missing_queue_parent", rt_no_parent))

        rt_missing_ancestor = self._base_runtime()
        rt_missing_ancestor["workers"].pop("run-old")
        cases.append(("missing_ancestor", rt_missing_ancestor))

        rt_non_retry_parent = self._base_runtime()
        rt_non_retry_parent["workers"]["run-retry-1"]["status"] = "failed"
        cases.append(("parent_not_retry_queued", rt_non_retry_parent))

        rt_wrong_task = self._base_runtime()
        rt_wrong_task["workers"]["run-old"]["task_id"] = "TASK-OTHER"
        cases.append(("parent_wrong_task", rt_wrong_task))

        rt_wrong_gen = self._base_runtime()
        rt_wrong_gen["workers"]["run-old"]["task_generation"] = 2
        cases.append(("parent_wrong_generation", rt_wrong_gen))

        rt_wrong_queue = self._base_runtime()
        rt_wrong_queue["workers"]["run-old"]["queue_event_id"] = "evt-other"
        cases.append(("parent_wrong_queue", rt_wrong_queue))

        rt_wrong_receipt = self._base_runtime()
        rt_wrong_receipt["workers"]["run-old"]["recovery_receipt_id"] = "rcpt-other"
        cases.append(("parent_wrong_receipt", rt_wrong_receipt))

        rt_worker_parent_conflict = self._base_runtime()
        rt_worker_parent_conflict["workers"]["run-retry-2"]["parent_run_id"] = "run-old"
        cases.append(("worker_parent_mismatch", rt_worker_parent_conflict))

        rt_dual_parent_conflict = self._base_runtime()
        rt_dual_parent_conflict["queue"]["events"]["evt-1"]["approval_parent_run_id"] = "run-other"
        cases.append(("conflicting_queue_parents", rt_dual_parent_conflict))

        rt_cycle = self._base_runtime()
        rt_cycle["workers"]["run-retry-1"]["parent_run_id"] = "run-retry-2"
        cases.append(("parent_cycle", rt_cycle))

        rt_missing_cand_parent = self._base_runtime()
        rt_missing_cand_parent["workers"]["run-retry-2"].pop("parent_run_id", None)
        cases.append(("missing_candidate_parent", rt_missing_cand_parent))

        for label, rt in cases:
            with self.subTest(case=label):
                self.assertFalse(
                    common.worker_run_matches_recovery_replacement(
                        rt,
                        receipt_id="rcpt-1",
                        task_id="TASK-1",
                        task_generation=1,
                        queue_event_id="evt-1",
                        replacement_run_id="run-old",
                        candidate_run_id="run-retry-2",
                    )
                )

        # Direct candidate == replacement rejects corrupted parent or invalid hop-0 lineage when runtime_state is given.
        for label, mutate_direct in (
            ("direct_non_empty_worker_parent", lambda r: r["workers"]["run-old"].__setitem__("parent_run_id", "unrelated-run")),
            ("direct_non_empty_queue_retry_parent", lambda r: r["queue"]["events"]["evt-1"].__setitem__("retry_parent_run_id", "unrelated-run")),
            ("direct_nested_run_conflict", lambda r: r["workers"]["run-old"].__setitem__("request_snapshot", {"metadata": {"run_id": "prior-run"}})),
            ("direct_invalid_hop0_lineage", lambda r: r["queue"]["events"]["evt-1"].__setitem__(common.RECOVERY_RETRY_LINEAGE_KEY, {
                "schema_version": 1,
                "receipt_id": "rcpt-1",
                "task_id": "TASK-1",
                "task_generation": 1,
                "queue_event_id": "evt-1",
                "root_run_id": "run-old",
                "root_reason": "owned_ready_dispatch",
                "latest_run_id": "run-other",
                "latest_parent_run_id": "run-old",
                "latest_status": "started",
                "retry_hop_count": 1,
            })),
        ):
            with self.subTest(direct_case=label):
                rt_direct_bad = {
                    "queue": {
                        "events": {
                            "evt-1": {
                                "status": "started",
                                "run_id": "run-old",
                                "lease_owner": "run-old",
                                "recovery_receipt_id": "rcpt-1",
                                "intent": {
                                    "event_id": "evt-1",
                                    "task_id": "TASK-1",
                                    "task_generation": 1,
                                    "recovery_receipt_id": "rcpt-1",
                                    "reason": "owned_ready_dispatch",
                                },
                            }
                        }
                    },
                    "workers": {
                        "run-old": {
                            "run_id": "run-old",
                            "task_id": "TASK-1",
                            "task_generation": 1,
                            "queue_event_id": "evt-1",
                            "recovery_receipt_id": "rcpt-1",
                            "status": "running",
                            "parent_run_id": None,
                        }
                    },
                }
                mutate_direct(rt_direct_bad)
                self.assertFalse(
                    common.worker_run_matches_recovery_replacement(
                        rt_direct_bad,
                        receipt_id="rcpt-1",
                        task_id="TASK-1",
                        task_generation=1,
                        queue_event_id="evt-1",
                        replacement_run_id="run-old",
                        candidate_run_id="run-old",
                    )
                )

    def test_resolved_recovery_replacement_root_run_id(self) -> None:
        def _make_state() -> dict[str, Any]:
            return {
                "queue": {
                    "events": {
                        "evt-1": {
                            "status": "started",
                            "run_id": "run-old",
                            "lease_owner": "run-old",
                            "recovery_receipt_id": "rcpt-1",
                            "intent": {
                                "event_id": "evt-1",
                                "task_id": "TASK-1",
                                "task_generation": 1,
                                "recovery_receipt_id": "rcpt-1",
                                "reason": "owned_ready_dispatch",
                            },
                        }
                    }
                },
                "workers": {
                    "run-old": {
                        "run_id": "run-old",
                        "task_id": "TASK-1",
                        "task_generation": 1,
                        "queue_event_id": "evt-1",
                        "recovery_receipt_id": "rcpt-1",
                        "status": "running",
                        "parent_run_id": None,
                        "request_snapshot": {"reason": "owned_ready_dispatch"},
                    }
                },
            }

        # Initial hop-0 active worker resolves to itself.
        rt0 = _make_state()
        q0 = rt0["queue"]["events"]["evt-1"]
        w0 = rt0["workers"]["run-old"]
        self.assertTrue(common.record_recovery_retry_lineage_start(rt0, q0, w0))
        self.assertEqual(
            common.resolved_recovery_replacement_root_run_id(
                rt0,
                queue_record=q0,
                receipt_id="rcpt-1",
                task_id="TASK-1",
                task_generation=1,
                queue_event_id="evt-1",
                worker=w0,
            ),
            "run-old",
        )

        # Queued pre-materialization retry (both retry_parent_run_id and approval_parent_run_id)
        # resolves to run-old, even after ancestor eviction when lineage is present.
        for parent_field in ("retry_parent_run_id", "approval_parent_run_id"):
            with self.subTest(queued_parent_field=parent_field):
                rt_q = _make_state()
                q_q = rt_q["queue"]["events"]["evt-1"]
                w_q = rt_q["workers"]["run-old"]
                self.assertTrue(common.record_recovery_retry_lineage_start(rt_q, q_q, w_q))
                w_q["status"] = "retry_queued"
                self.assertTrue(common.record_recovery_retry_lineage_requeue(rt_q, q_q, w_q))
                q_q["status"] = "queued"
                q_q.pop("run_id", None)
                q_q.pop("lease_owner", None)
                q_q[parent_field] = "run-old"
                self.assertEqual(
                    common.resolved_recovery_replacement_root_run_id(
                        rt_q,
                        queue_record=q_q,
                        receipt_id="rcpt-1",
                        task_id="TASK-1",
                        task_generation=1,
                        queue_event_id="evt-1",
                        worker=None,
                    ),
                    "run-old",
                )
                # Evict run-old from workers -> lineage still resolves run-old.
                rt_q["workers"].pop("run-old")
                self.assertEqual(
                    common.resolved_recovery_replacement_root_run_id(
                        rt_q,
                        queue_record=q_q,
                        receipt_id="rcpt-1",
                        task_id="TASK-1",
                        task_generation=1,
                        queue_event_id="evt-1",
                        worker=None,
                    ),
                    "run-old",
                )
        for transient_status in ("pending", "retry_backoff"):
            with self.subTest(transient_queued_status=transient_status):
                rt_tr = copy.deepcopy(rt0)
                q_tr = rt_tr["queue"]["events"]["evt-1"]
                rt_tr["workers"]["run-old"]["status"] = "retry_queued"
                self.assertTrue(
                    common.record_recovery_retry_lineage_requeue(
                        rt_tr, q_tr, rt_tr["workers"]["run-old"]
                    )
                )
                q_tr["status"] = transient_status
                q_tr.pop("run_id", None)
                q_tr.pop("lease_owner", None)
                q_tr["retry_parent_run_id"] = "run-old"
                self.assertEqual(
                    common.resolved_recovery_replacement_root_run_id(
                        rt_tr,
                        queue_record=q_tr,
                        receipt_id="rcpt-1",
                        task_id="TASK-1",
                        task_generation=1,
                        queue_event_id="evt-1",
                        worker=None,
                    ),
                    "run-old",
                )
                rt_tr["workers"].pop("run-old")
                self.assertEqual(
                    common.resolved_recovery_replacement_root_run_id(
                        rt_tr,
                        queue_record=q_tr,
                        receipt_id="rcpt-1",
                        task_id="TASK-1",
                        task_generation=1,
                        queue_event_id="evt-1",
                        worker=None,
                    ),
                    "run-old",
                )
        # Retained ancestor actor/role mismatch fails closed across root resolver and retry checks.
        rt_actor = self._base_runtime()
        rt_actor["queue"]["events"]["evt-1"]["intent"]["reason"] = "owned_ready_dispatch"
        rt_actor["queue"]["events"]["evt-1"]["intent"]["target_agent"] = "Codex"
        rt_actor["queue"]["events"]["evt-1"]["intent"]["target_display_name"] = "Codex"
        for wid in ("run-old", "run-retry-1", "run-retry-2"):
            rt_actor["workers"][wid]["agent_id"] = "codex1_1"
            rt_actor["workers"][wid]["logical_agent_id"] = "codex"
            rt_actor["workers"][wid]["request_snapshot"] = {"reason": "owned_ready_dispatch"}
        self.assertTrue(
            common.validated_retained_retry_ancestry(
                None,
                rt_actor["workers"],
                start_parent_run_id="run-retry-1",
                expected_actor_norm="codex",
                expected_role="owner",
                require_actor=True,
            )
        )
        self.assertEqual(
            common.resolved_recovery_replacement_root_run_id(
                rt_actor,
                queue_record=rt_actor["queue"]["events"]["evt-1"],
                receipt_id="rcpt-1",
                task_id="TASK-1",
                task_generation=1,
                queue_event_id="evt-1",
                worker=rt_actor["workers"]["run-retry-2"],
            ),
            "run-old",
        )
        rt_bad_actor = copy.deepcopy(rt_actor)
        rt_bad_actor["workers"]["run-old"]["logical_agent_id"] = "codex2"
        self.assertFalse(
            common.validated_retained_retry_ancestry(
                None,
                rt_bad_actor["workers"],
                start_parent_run_id="run-retry-1",
                expected_actor_norm="codex",
                expected_role="owner",
            )
        )
        self.assertIsNone(
            common.resolved_recovery_replacement_root_run_id(
                rt_bad_actor,
                queue_record=rt_bad_actor["queue"]["events"]["evt-1"],
                receipt_id="rcpt-1",
                task_id="TASK-1",
                task_generation=1,
                queue_event_id="evt-1",
                worker=rt_bad_actor["workers"]["run-retry-2"],
            )
        )
        self.assertFalse(
            common.worker_run_matches_recovery_replacement(
                rt_bad_actor,
                receipt_id="rcpt-1",
                task_id="TASK-1",
                task_generation=1,
                queue_event_id="evt-1",
                replacement_run_id="run-old",
                candidate_run_id="run-retry-2",
            )
        )
        rt_bad_parent_actor = copy.deepcopy(rt_bad_actor)
        rt_bad_parent_actor["workers"].pop("run-retry-2")
        rt_bad_parent_actor["queue"]["events"]["evt-1"]["status"] = "queued"
        rt_bad_parent_actor["queue"]["events"]["evt-1"].pop("run_id", None)
        rt_bad_parent_actor["queue"]["events"]["evt-1"].pop("lease_owner", None)
        rt_bad_parent_actor["queue"]["events"]["evt-1"]["retry_parent_run_id"] = "run-retry-1"
        self.assertFalse(
            common.worker_retry_parent_matches_recovery_replacement(
                rt_bad_parent_actor,
                receipt_id="rcpt-1",
                task_id="TASK-1",
                task_generation=1,
                queue_event_id="evt-1",
                replacement_run_id="run-old",
                parent_run_id="run-retry-1",
            )
        )

        # Active 1-hop and 2-hop retries (recorded and unrecorded) resolve to run-old.
        rt_2h = self._base_runtime()
        rt_2h["queue"]["events"]["evt-1"]["intent"]["reason"] = "owned_ready_dispatch"
        for wid in ("run-old", "run-retry-1", "run-retry-2"):
            rt_2h["workers"][wid]["request_snapshot"] = {"reason": "owned_ready_dispatch"}
        self.assertEqual(
            common.resolved_recovery_replacement_root_run_id(
                rt_2h,
                queue_record=rt_2h["queue"]["events"]["evt-1"],
                receipt_id="rcpt-1",
                task_id="TASK-1",
                task_generation=1,
                queue_event_id="evt-1",
                worker=rt_2h["workers"]["run-retry-2"],
            ),
            "run-old",
        )
        # Recorded lineage 2-hop retry also resolves to run-old.
        rt_rec = _make_state()
        q_rec = rt_rec["queue"]["events"]["evt-1"]
        w_r0 = rt_rec["workers"]["run-old"]
        self.assertTrue(common.record_recovery_retry_lineage_start(rt_rec, q_rec, w_r0))
        w_r0["status"] = "retry_queued"
        self.assertTrue(common.record_recovery_retry_lineage_requeue(rt_rec, q_rec, w_r0))
        q_rec["retry_parent_run_id"] = "run-old"
        w_r1 = {
            "run_id": "run-retry-1",
            "task_id": "TASK-1",
            "task_generation": 1,
            "queue_event_id": "evt-1",
            "recovery_receipt_id": "rcpt-1",
            "status": "running",
            "parent_run_id": "run-old",
            "request_snapshot": {"reason": "owned_ready_dispatch"},
        }
        rt_rec["workers"]["run-retry-1"] = w_r1
        q_rec["run_id"] = "run-retry-1"
        q_rec["lease_owner"] = "run-retry-1"
        self.assertTrue(common.record_recovery_retry_lineage_start(rt_rec, q_rec, w_r1))
        self.assertEqual(
            common.resolved_recovery_replacement_root_run_id(
                rt_rec,
                queue_record=q_rec,
                receipt_id="rcpt-1",
                task_id="TASK-1",
                task_generation=1,
                queue_event_id="evt-1",
                worker=w_r1,
            ),
            "run-old",
        )

        # Reject mismatched worker.parent_run_id, unproven parent, active worker on queued retry,
        # dual queue parents, and tampered lineage.
        bad_parent_rt = copy.deepcopy(rt_rec)
        bad_parent_rt["workers"]["run-retry-1"]["parent_run_id"] = "run-other"
        self.assertIsNone(
            common.resolved_recovery_replacement_root_run_id(
                bad_parent_rt,
                queue_record=bad_parent_rt["queue"]["events"]["evt-1"],
                receipt_id="rcpt-1",
                task_id="TASK-1",
                task_generation=1,
                queue_event_id="evt-1",
                worker=bad_parent_rt["workers"]["run-retry-1"],
            )
        )
        unproven_rt = _make_state()
        unproven_rt["queue"]["events"]["evt-1"]["retry_parent_run_id"] = "unrelated-run"
        unproven_w = {
            "run_id": "run-new",
            "task_id": "TASK-1",
            "task_generation": 1,
            "queue_event_id": "evt-1",
            "recovery_receipt_id": "rcpt-1",
            "status": "running",
            "parent_run_id": "unrelated-run",
            "request_snapshot": {"reason": "owned_ready_dispatch"},
        }
        self.assertIsNone(
            common.resolved_recovery_replacement_root_run_id(
                unproven_rt,
                queue_record=unproven_rt["queue"]["events"]["evt-1"],
                receipt_id="rcpt-1",
                task_id="TASK-1",
                task_generation=1,
                queue_event_id="evt-1",
                worker=unproven_w,
            )
        )
        active_queued_rt = _make_state()
        active_queued_rt["queue"]["events"]["evt-1"]["status"] = "queued"
        active_queued_rt["queue"]["events"]["evt-1"].pop("run_id", None)
        active_queued_rt["queue"]["events"]["evt-1"].pop("lease_owner", None)
        active_queued_rt["queue"]["events"]["evt-1"]["retry_parent_run_id"] = "run-old"
        self.assertIsNone(
            common.resolved_recovery_replacement_root_run_id(
                active_queued_rt,
                queue_record=active_queued_rt["queue"]["events"]["evt-1"],
                receipt_id="rcpt-1",
                task_id="TASK-1",
                task_generation=1,
                queue_event_id="evt-1",
                worker=None,
            )
        )
        dual_parent_rt = copy.deepcopy(active_queued_rt)
        dual_parent_rt["workers"]["run-old"]["status"] = "retry_queued"
        dual_parent_rt["queue"]["events"]["evt-1"]["approval_parent_run_id"] = "run-old"
        self.assertIsNone(
            common.resolved_recovery_replacement_root_run_id(
                dual_parent_rt,
                queue_record=dual_parent_rt["queue"]["events"]["evt-1"],
                receipt_id="rcpt-1",
                task_id="TASK-1",
                task_generation=1,
                queue_event_id="evt-1",
                worker=None,
            )
        )
        tampered_lineage_rt = copy.deepcopy(rt_rec)
        tampered_lineage_rt["queue"]["events"]["evt-1"][common.RECOVERY_RETRY_LINEAGE_KEY]["root_run_id"] = "run-retry-1"
        self.assertIsNone(
            common.resolved_recovery_replacement_root_run_id(
                tampered_lineage_rt,
                queue_record=tampered_lineage_rt["queue"]["events"]["evt-1"],
                receipt_id="rcpt-1",
                task_id="TASK-1",
                task_generation=1,
                queue_event_id="evt-1",
                worker=tampered_lineage_rt["workers"]["run-retry-1"],
            )
        )

    def test_cross_copy_queue_and_worker_binding_validators(self) -> None:
        base_record = {
            "status": "started",
            "run_id": "run-retry-2",
            "lease_owner": "run-retry-2",
            "recovery_receipt_id": "rcpt-1",
            "intent": {
                "event_id": "evt-1",
                "task_id": "TASK-1",
                "task_generation": 1,
                "metadata": {
                    "task_id": "TASK-1",
                    "task_generation": 1,
                    "queue_event_id": "evt-1",
                    "recovery_receipt_id": "rcpt-1",
                },
            },
        }
        self.assertEqual(
            common.validated_queue_intent_binding(
                base_record, event_id="evt-1", task_id="TASK-1", task_generation=1
            ),
            (True, "rcpt-1"),
        )
        # Conflicting metadata fields must fail closed.
        for key, bad_val in (
            ("task_generation", 2),
            ("task_id", "TASK-OTHER"),
            ("queue_event_id", "evt-other"),
            ("recovery_receipt_id", "rcpt-other"),
            ("run_id", "run-other"),
            ("worker_run_id", "run-other"),
            ("parent_run_id", "unrelated-parent"),
            ("retry_parent_run_id", "unrelated-parent"),
            ("approval_parent_run_id", "unrelated-parent"),
        ):
            with self.subTest(queue_meta_conflict=key):
                bad = copy.deepcopy(base_record)
                bad["intent"]["metadata"][key] = bad_val
                self.assertEqual(
                    common.validated_queue_intent_binding(
                        bad, event_id="evt-1", task_id="TASK-1", task_generation=1
                    ),
                    (False, ""),
                )
        for top_key, bad_val in (
            ("run_id", "run-other"),
            ("worker_run_id", "run-other"),
            ("parent_run_id", "unrelated-parent"),
        ):
            with self.subTest(queue_intent_top_conflict=top_key):
                bad = copy.deepcopy(base_record)
                bad["intent"][top_key] = bad_val
                self.assertEqual(
                    common.validated_queue_intent_binding(
                        bad, event_id="evt-1", task_id="TASK-1", task_generation=1
                    ),
                    (False, ""),
                )
        # Matching run/parent copies and unlaunched pending/retry_backoff records validate cleanly.
        matched_record = copy.deepcopy(base_record)
        matched_record["retry_parent_run_id"] = "run-old"
        matched_record["intent"]["run_id"] = "run-retry-2"
        matched_record["intent"]["parent_run_id"] = "run-old"
        matched_record["intent"]["metadata"]["run_id"] = "run-retry-2"
        matched_record["intent"]["metadata"]["parent_run_id"] = "run-old"
        self.assertEqual(
            common.validated_queue_intent_binding(
                matched_record, event_id="evt-1", task_id="TASK-1", task_generation=1
            ),
            (True, "rcpt-1"),
        )
        unlaunched_record = {
            "status": "pending",
            "recovery_receipt_id": "rcpt-1",
            "retry_parent_run_id": "run-old",
            "intent": copy.deepcopy(base_record["intent"]),
        }
        self.assertEqual(
            common.validated_queue_intent_binding(
                unlaunched_record, event_id="evt-1", task_id="TASK-1", task_generation=1
            ),
            (True, "rcpt-1"),
        )
        unlaunched_bad_run = copy.deepcopy(unlaunched_record)
        unlaunched_bad_run["intent"]["metadata"]["run_id"] = "run-other"
        self.assertEqual(
            common.validated_queue_intent_binding(
                unlaunched_bad_run, event_id="evt-1", task_id="TASK-1", task_generation=1
            ),
            (False, ""),
        )
        unlaunched_bad_parent = copy.deepcopy(unlaunched_record)
        unlaunched_bad_parent["intent"]["metadata"]["parent_run_id"] = "unrelated-parent"
        self.assertEqual(
            common.validated_queue_intent_binding(
                unlaunched_bad_parent, event_id="evt-1", task_id="TASK-1", task_generation=1
            ),
            (False, ""),
        )
        with self.subTest(queue_record_receipt_without_intent_receipt=True):
            bad_record_receipt = copy.deepcopy(base_record)
            bad_record_receipt["recovery_receipt_id"] = "rcpt-other"
            bad_record_receipt["intent"].pop("recovery_receipt_id", None)
            bad_record_receipt["intent"]["metadata"].pop("recovery_receipt_id", None)
            self.assertEqual(
                common.validated_queue_intent_binding(
                    bad_record_receipt, event_id="evt-1", task_id="TASK-1", task_generation=1
                ),
                (False, ""),
            )

        # Metadata-only receipt on queue intent is valid for both validator and lineage check.
        rt_meta_only = self._base_runtime()
        rt_meta_only["queue"]["events"]["evt-1"]["intent"].pop("recovery_receipt_id", None)
        rt_meta_only["queue"]["events"]["evt-1"]["intent"]["metadata"] = {
            "recovery_receipt_id": "rcpt-1"
        }
        self.assertTrue(
            common.worker_run_matches_recovery_replacement(
                rt_meta_only,
                receipt_id="rcpt-1",
                task_id="TASK-1",
                task_generation=1,
                queue_event_id="evt-1",
                replacement_run_id="run-old",
                candidate_run_id="run-retry-2",
            )
        )
        rt_meta_bad = copy.deepcopy(rt_meta_only)
        rt_meta_bad["workers"]["run-retry-2"]["request_snapshot"] = {
            "task_generation": 2,
            "metadata": {"queue_event_id": "evt-1"},
        }
        self.assertFalse(
            common.worker_run_matches_recovery_replacement(
                rt_meta_bad,
                receipt_id="rcpt-1",
                task_id="TASK-1",
                task_generation=1,
                queue_event_id="evt-1",
                replacement_run_id="run-old",
                candidate_run_id="run-retry-2",
            )
        )
        self.assertEqual(
            common.validated_worker_nested_bindings(
                rt_meta_bad["workers"]["run-retry-2"],
                event_id="evt-1",
                task_id="TASK-1",
                task_generation=1,
            ),
            (False, ""),
        )

        # Nested run_id, worker_run_id, and parent_run_id conflicts must fail closed.
        valid_worker = {
            "run_id": "run-child",
            "parent_run_id": "run-parent",
            "task_id": "TASK-1",
            "task_generation": 1,
            "queue_event_id": "evt-1",
            "recovery_receipt_id": "rcpt-1",
            "metadata": {"run_id": "run-child", "parent_run_id": "run-parent"},
            "request_snapshot": {
                "run_id": "run-child",
                "parent_run_id": "run-parent",
                "metadata": {
                    "run_id": "run-child",
                    "parent_run_id": "run-parent",
                    "recovery_receipt_id": "rcpt-1",
                },
            },
        }
        self.assertEqual(
            common.validated_worker_nested_bindings(
                valid_worker, event_id="evt-1", task_id="TASK-1", task_generation=1
            ),
            (True, "rcpt-1"),
        )
        for label, mutate in (
            ("snap_meta_run_conflict", lambda w: w["request_snapshot"]["metadata"].__setitem__("run_id", "prior-run")),
            ("snap_run_conflict", lambda w: w["request_snapshot"].__setitem__("run_id", "prior-run")),
            ("worker_meta_run_conflict", lambda w: w["metadata"].__setitem__("run_id", "prior-run")),
            ("alt_worker_run_conflict", lambda w: w.__setitem__("worker_run_id", "prior-run")),
            ("self_parent", lambda w: w.__setitem__("parent_run_id", "run-child")),
            ("snap_meta_parent_conflict", lambda w: w["request_snapshot"]["metadata"].__setitem__("parent_run_id", "other-parent")),
            ("worker_meta_retry_parent_conflict", lambda w: w["metadata"].__setitem__("retry_parent_run_id", "other-parent")),
            ("non_str_run_id", lambda w: w["request_snapshot"]["metadata"].__setitem__("run_id", 123)),
            ("non_str_parent_run_id", lambda w: w.__setitem__("parent_run_id", 123)),
            ("worker_event_id_conflict", lambda w: w.__setitem__("event_id", "evt-other")),
            ("snap_event_id_conflict", lambda w: w["request_snapshot"].__setitem__("event_id", "evt-other")),
            ("snap_meta_event_id_conflict", lambda w: w["request_snapshot"]["metadata"].__setitem__("event_id", "evt-other")),
            ("worker_meta_event_id_conflict", lambda w: w["metadata"].__setitem__("event_id", "evt-other")),
            ("worker_meta_queue_event_id_conflict", lambda w: w["metadata"].__setitem__("queue_event_id", "evt-other")),
            ("non_str_snap_meta_event_id", lambda w: w["request_snapshot"]["metadata"].__setitem__("event_id", 99)),
            ("non_str_worker_receipt", lambda w: w.__setitem__("recovery_receipt_id", 99)),
        ):
            with self.subTest(nested_run_or_parent_case=label):
                bad_w = copy.deepcopy(valid_worker)
                mutate(bad_w)
                self.assertEqual(
                    common.validated_worker_nested_bindings(
                        bad_w, event_id="evt-1", task_id="TASK-1", task_generation=1
                    ),
                    (False, ""),
                )

        # Non-string queue_event_id / event_id / recovery_receipt_id in queue intent fails closed.
        for bad_q_label, bad_q_mut in (
            ("non_str_intent_event_id", lambda q: q["intent"].__setitem__("event_id", 42)),
            ("non_str_intent_meta_qid", lambda q: q["intent"]["metadata"].__setitem__("queue_event_id", 42)),
            ("non_str_record_receipt", lambda q: q.__setitem__("recovery_receipt_id", 42)),
        ):
            with self.subTest(queue_non_str_case=bad_q_label):
                bad_q = copy.deepcopy(base_record)
                bad_q_mut(bad_q)
                self.assertEqual(
                    common.validated_queue_intent_binding(
                        bad_q, event_id="evt-1", task_id="TASK-1", task_generation=1
                    ),
                    (False, ""),
                )

        # Retained retry ancestor with conflicting nested event_id fails closed.
        bad_anc_workers = {
            "run-old": {
                "run_id": "run-old",
                "task_id": "TASK-1",
                "task_generation": 1,
                "queue_event_id": "evt-1",
                "logical_agent_id": "codex",
                "request_snapshot": {
                    "reason": "owned_ready_dispatch",
                    "metadata": {"event_id": "evt-other"},
                },
            }
        }
        self.assertFalse(
            common.validated_retained_retry_ancestry(
                None,
                bad_anc_workers,
                start_parent_run_id="run-old",
                expected_actor_norm="codex",
                expected_role="owner",
            )
        )

    def test_worker_retry_parent_matches_recovery_replacement(self) -> None:
        rt = self._base_runtime()
        self.assertTrue(
            common.worker_retry_parent_matches_recovery_replacement(
                rt,
                receipt_id="rcpt-1",
                task_id="TASK-1",
                task_generation=1,
                queue_event_id="evt-1",
                replacement_run_id="run-old",
                parent_run_id="run-old",
            )
        )
        self.assertTrue(
            common.worker_retry_parent_matches_recovery_replacement(
                rt,
                receipt_id="rcpt-1",
                task_id="TASK-1",
                task_generation=1,
                queue_event_id="evt-1",
                replacement_run_id="run-old",
                parent_run_id="run-retry-1",
            )
        )
        negative_cases = []
        negative_cases.append(("unknown_parent", copy.deepcopy(rt), "run-unknown"))
        negative_cases.append(("empty_parent", copy.deepcopy(rt), ""))

        rt_not_retry_queued = copy.deepcopy(rt)
        rt_not_retry_queued["workers"]["run-retry-1"]["status"] = "failed"
        negative_cases.append(("parent_not_retry_queued", rt_not_retry_queued, "run-retry-1"))

        rt_wrong_task = copy.deepcopy(rt)
        rt_wrong_task["workers"]["run-old"]["task_id"] = "TASK-OTHER"
        negative_cases.append(("parent_wrong_task", rt_wrong_task, "run-retry-1"))

        rt_wrong_gen = copy.deepcopy(rt)
        rt_wrong_gen["workers"]["run-old"]["task_generation"] = 2
        negative_cases.append(("parent_wrong_gen", rt_wrong_gen, "run-retry-1"))

        rt_wrong_queue = copy.deepcopy(rt)
        rt_wrong_queue["workers"]["run-old"]["queue_event_id"] = "evt-other"
        negative_cases.append(("parent_wrong_queue", rt_wrong_queue, "run-retry-1"))

        rt_wrong_receipt = copy.deepcopy(rt)
        rt_wrong_receipt["workers"]["run-old"]["recovery_receipt_id"] = "rcpt-other"
        negative_cases.append(("parent_wrong_receipt", rt_wrong_receipt, "run-retry-1"))

        rt_cycle = copy.deepcopy(rt)
        rt_cycle["workers"]["run-old"]["parent_run_id"] = "run-retry-1"
        rt_cycle["workers"]["run-old"]["run_id"] = "run-old"
        negative_cases.append(("cycle_to_unrelated_target", rt_cycle, "run-retry-1"))

        rt_bad_nested = copy.deepcopy(rt)
        rt_bad_nested["workers"]["run-retry-1"]["request_snapshot"] = {
            "task_generation": 2,
            "metadata": {"queue_event_id": "evt-1"},
        }
        negative_cases.append(("bad_nested_binding", rt_bad_nested, "run-retry-1"))

        for label, case_rt, parent_id in negative_cases:
            with self.subTest(case=label):
                target = "run-missing" if label == "cycle_to_unrelated_target" else "run-old"
                self.assertFalse(
                    common.worker_retry_parent_matches_recovery_replacement(
                        case_rt,
                        receipt_id="rcpt-1",
                        task_id="TASK-1",
                        task_generation=1,
                        queue_event_id="evt-1",
                        replacement_run_id=target,
                        parent_run_id=parent_id,
                    )
                )

    def test_recovery_retry_lineage_rollover_and_fail_closed(self) -> None:
        def _make_worker(
            run_id: str,
            *,
            status: str,
            parent_run_id: str | None = None,
            reason: str = "owned_in_progress_dispatch",
            receipt_id: str = "rcpt-1",
        ) -> dict[str, Any]:
            return {
                "run_id": run_id,
                "task_id": "TASK-1",
                "task_generation": 1,
                "queue_event_id": "evt-1",
                "recovery_receipt_id": receipt_id,
                "status": status,
                "parent_run_id": parent_run_id,
                "request_snapshot": {
                    "task_id": "TASK-1",
                    "task_generation": 1,
                    "reason": reason,
                    "metadata": {
                        "task_id": "TASK-1",
                        "task_generation": 1,
                        "queue_event_id": "evt-1",
                        "recovery_receipt_id": receipt_id,
                    },
                },
            }

        q_record: dict[str, Any] = {
            "event_id": "evt-1",
            "status": "started",
            "run_id": "run-old",
            "lease_owner": "run-old",
            "recovery_receipt_id": "rcpt-1",
            "intent": {
                "event_id": "evt-1",
                "task_id": "TASK-1",
                "task_generation": 1,
                "reason": "owned_in_progress_dispatch",
                "recovery_receipt_id": "rcpt-1",
            },
        }
        w_old = _make_worker("run-old", status="running", parent_run_id=None)
        rt: dict[str, Any] = {
            "workers": {"run-old": w_old},
            "queue": {"events": {"evt-1": q_record}},
        }
        # Non-recovery worker does not record lineage.
        non_rec_q = copy.deepcopy(q_record)
        non_rec_q.pop("recovery_receipt_id")
        non_rec_q["intent"].pop("recovery_receipt_id")
        self.assertFalse(
            common.record_recovery_retry_lineage_start(
                rt, non_rec_q, _make_worker("run-ord", status="running", receipt_id="")
            )
        )
        self.assertNotIn(common.RECOVERY_RETRY_LINEAGE_KEY, non_rec_q)

        # Hop 0 start + idempotent replay
        self.assertTrue(common.record_recovery_retry_lineage_start(rt, q_record, w_old))
        self.assertTrue(common.record_recovery_retry_lineage_start(rt, q_record, w_old))
        ok, parsed = common.validated_recovery_retry_lineage(
            q_record,
            receipt_id="rcpt-1",
            task_id="TASK-1",
            task_generation=1,
            queue_event_id="evt-1",
            replacement_run_id="run-old",
        )
        self.assertTrue(ok)
        self.assertEqual(parsed["retry_hop_count"], 0)
        self.assertEqual(parsed["latest_status"], "started")

        # Hop 0 requeue, evict run-old while awaiting dispatch, verify retry_parent matches
        w_old["status"] = "retry_queued"
        q_record["status"] = "queued"
        q_record["retry_parent_run_id"] = "run-old"
        self.assertTrue(common.record_recovery_retry_lineage_requeue(rt, q_record, w_old))
        self.assertTrue(common.record_recovery_retry_lineage_requeue(rt, q_record, w_old))

        rt_evicted_0 = copy.deepcopy(rt)
        rt_evicted_0["workers"].pop("run-old")
        self.assertTrue(
            common.worker_retry_parent_matches_recovery_replacement(
                rt_evicted_0,
                receipt_id="rcpt-1",
                task_id="TASK-1",
                task_generation=1,
                queue_event_id="evt-1",
                replacement_run_id="run-old",
                parent_run_id="run-old",
            )
        )

        # Hop 1 start even with run-old already evicted
        w_r1 = _make_worker("run-retry-1", status="running", parent_run_id="run-old")
        rt_evicted_0["workers"]["run-retry-1"] = w_r1
        q_evicted_0 = rt_evicted_0["queue"]["events"]["evt-1"]
        q_evicted_0["status"] = "started"
        q_evicted_0["run_id"] = "run-retry-1"
        q_evicted_0["lease_owner"] = "run-retry-1"
        self.assertTrue(common.record_recovery_retry_lineage_start(rt_evicted_0, q_evicted_0, w_r1))
        self.assertTrue(
            common.worker_run_matches_recovery_replacement(
                rt_evicted_0,
                receipt_id="rcpt-1",
                task_id="TASK-1",
                task_generation=1,
                queue_event_id="evt-1",
                replacement_run_id="run-old",
                candidate_run_id="run-retry-1",
            )
        )

        # Hop 1 -> Hop 2 -> Hop 3 with run-old and run-retry-1 evicted
        w_r1["status"] = "retry_queued"
        q_evicted_0["status"] = "queued"
        q_evicted_0["retry_parent_run_id"] = "run-retry-1"
        self.assertTrue(common.record_recovery_retry_lineage_requeue(rt_evicted_0, q_evicted_0, w_r1))
        self.assertTrue(
            common.worker_retry_parent_matches_recovery_replacement(
                rt_evicted_0,
                receipt_id="rcpt-1",
                task_id="TASK-1",
                task_generation=1,
                queue_event_id="evt-1",
                replacement_run_id="run-old",
                parent_run_id="run-retry-1",
            )
        )
        w_r2 = _make_worker("run-retry-2", status="running", parent_run_id="run-retry-1")
        rt_evicted_0["workers"]["run-retry-2"] = w_r2
        q_evicted_0["status"] = "started"
        q_evicted_0["run_id"] = "run-retry-2"
        q_evicted_0["lease_owner"] = "run-retry-2"
        self.assertTrue(common.record_recovery_retry_lineage_start(rt_evicted_0, q_evicted_0, w_r2))
        w_r2["status"] = "retry_queued"
        q_evicted_0["status"] = "queued"
        q_evicted_0["retry_parent_run_id"] = "run-retry-2"
        self.assertTrue(common.record_recovery_retry_lineage_requeue(rt_evicted_0, q_evicted_0, w_r2))
        rt_evicted_0["workers"].pop("run-retry-1")
        w_r3 = _make_worker("run-retry-3", status="running", parent_run_id="run-retry-2")
        rt_evicted_0["workers"]["run-retry-3"] = w_r3
        q_evicted_0["status"] = "started"
        q_evicted_0["run_id"] = "run-retry-3"
        q_evicted_0["lease_owner"] = "run-retry-3"
        self.assertTrue(common.record_recovery_retry_lineage_start(rt_evicted_0, q_evicted_0, w_r3))
        self.assertEqual(q_evicted_0[common.RECOVERY_RETRY_LINEAGE_KEY]["retry_hop_count"], 3)
        self.assertTrue(
            common.worker_run_matches_recovery_replacement(
                rt_evicted_0,
                receipt_id="rcpt-1",
                task_id="TASK-1",
                task_generation=1,
                queue_event_id="evt-1",
                replacement_run_id="run-old",
                candidate_run_id="run-retry-3",
            )
        )

        # Pre-upgrade initialization without prior lineage field walks workers and populates lineage.
        rt_pre = self._base_runtime()
        rt_pre["queue"]["events"]["evt-1"]["intent"]["reason"] = "owned_in_progress_dispatch"
        self.assertTrue(
            common.record_recovery_retry_lineage_start(
                rt_pre,
                rt_pre["queue"]["events"]["evt-1"],
                rt_pre["workers"]["run-retry-2"],
            )
        )
        self.assertEqual(
            rt_pre["queue"]["events"]["evt-1"][common.RECOVERY_RETRY_LINEAGE_KEY]["retry_hop_count"],
            2,
        )

        # Fail-closed rejections across evicted ancestors
        neg_missing_lineage = copy.deepcopy(rt_evicted_0)
        neg_missing_lineage["queue"]["events"]["evt-1"].pop(common.RECOVERY_RETRY_LINEAGE_KEY)
        self.assertFalse(
            common.worker_run_matches_recovery_replacement(
                neg_missing_lineage,
                receipt_id="rcpt-1",
                task_id="TASK-1",
                task_generation=1,
                queue_event_id="evt-1",
                replacement_run_id="run-old",
                candidate_run_id="run-retry-3",
            )
        )

        neg_present_failed = copy.deepcopy(rt_evicted_0)
        neg_present_failed["workers"]["run-retry-2"]["status"] = "failed"
        self.assertFalse(
            common.worker_run_matches_recovery_replacement(
                neg_present_failed,
                receipt_id="rcpt-1",
                task_id="TASK-1",
                task_generation=1,
                queue_event_id="evt-1",
                replacement_run_id="run-old",
                candidate_run_id="run-retry-3",
            )
        )

        neg_wrong_status = copy.deepcopy(rt_evicted_0)
        neg_wrong_status["queue"]["events"]["evt-1"][common.RECOVERY_RETRY_LINEAGE_KEY]["latest_status"] = "retry_queued"
        self.assertFalse(
            common.worker_run_matches_recovery_replacement(
                neg_wrong_status,
                receipt_id="rcpt-1",
                task_id="TASK-1",
                task_generation=1,
                queue_event_id="evt-1",
                replacement_run_id="run-old",
                candidate_run_id="run-retry-3",
            )
        )

        neg_wrong_root = copy.deepcopy(rt_evicted_0)
        neg_wrong_root["queue"]["events"]["evt-1"][common.RECOVERY_RETRY_LINEAGE_KEY]["root_run_id"] = "run-other"
        self.assertFalse(
            common.worker_run_matches_recovery_replacement(
                neg_wrong_root,
                receipt_id="rcpt-1",
                task_id="TASK-1",
                task_generation=1,
                queue_event_id="evt-1",
                replacement_run_id="run-old",
                candidate_run_id="run-retry-3",
            )
        )

        neg_present_root_bad = copy.deepcopy(rt)
        neg_present_root_bad["workers"]["run-old"]["status"] = "failed"
        self.assertFalse(
            common.worker_retry_parent_matches_recovery_replacement(
                neg_present_root_bad,
                receipt_id="rcpt-1",
                task_id="TASK-1",
                task_generation=1,
                queue_event_id="evt-1",
                replacement_run_id="run-old",
                parent_run_id="run-old",
            )
        )

    def test_dispatch_retry_lineage_eviction_and_fail_closed(self) -> None:
        def _make_worker(
            run_id: str,
            *,
            status: str,
            parent_run_id: str | None = None,
            reason: str = "review_ready_dispatch",
            receipt_id: str = "",
            queue_event_id: str = "evt-succ",
        ) -> dict[str, Any]:
            meta: dict[str, Any] = {
                "task_id": "TASK-1",
                "task_generation": 3,
                "queue_event_id": queue_event_id,
            }
            if receipt_id:
                meta["recovery_receipt_id"] = receipt_id
            w: dict[str, Any] = {
                "run_id": run_id,
                "task_id": "TASK-1",
                "task_generation": 3,
                "queue_event_id": queue_event_id,
                "status": status,
                "parent_run_id": parent_run_id,
                "request_snapshot": {
                    "task_id": "TASK-1",
                    "task_generation": 3,
                    "reason": reason,
                    "metadata": meta,
                },
            }
            if receipt_id:
                w["recovery_receipt_id"] = receipt_id
            return w

        q_record: dict[str, Any] = {
            "event_id": "evt-succ",
            "status": "started",
            "run_id": "run-s1",
            "lease_owner": "run-s1",
            "intent": {
                "event_id": "evt-succ",
                "task_id": "TASK-1",
                "task_generation": 3,
                "reason": "review_ready_dispatch",
            },
        }
        w_s1 = _make_worker("run-s1", status="running")
        rt: dict[str, Any] = {
            "workers": {"run-s1": w_s1},
            "queue": {"events": {"evt-succ": q_record}},
        }

        # Hop 0 requeue -> evict run-s1 -> validated
        w_s1["status"] = "retry_queued"
        q_record["status"] = "queued"
        q_record["retry_parent_run_id"] = "run-s1"
        self.assertTrue(common.record_dispatch_retry_lineage_requeue(rt, q_record, w_s1))
        self.assertTrue(common.record_dispatch_retry_lineage_requeue(rt, q_record, w_s1))
        ok0, parsed0 = common.validated_dispatch_retry_lineage(
            q_record,
            task_id="TASK-1",
            task_generation=3,
            queue_event_id="evt-succ",
            expected_reason="review_ready_dispatch",
        )
        self.assertTrue(ok0)
        self.assertEqual(parsed0["retry_hop_count"], 0)
        self.assertEqual(parsed0["latest_status"], "retry_queued")

        rt_evicted_1 = copy.deepcopy(rt)
        rt_evicted_1["workers"].pop("run-s1")
        self.assertTrue(
            common.worker_retry_parent_matches_dispatch_lineage(
                rt_evicted_1,
                queue_record=q_record,
                task_id="TASK-1",
                task_generation=3,
                queue_event_id="evt-succ",
                parent_run_id="run-s1",
                expected_reason="review_ready_dispatch",
                forbidden_run_id="run-old",
                forbidden_queue_event_id="evt-old",
                forbidden_receipt_id="rcpt-1",
            )
        )

        # Hop 1 start -> requeue -> evict run-s2 -> Hop 2 start -> validated
        w_s2 = _make_worker("run-s2", status="running", parent_run_id="run-s1")
        q_ev1 = rt_evicted_1["queue"]["events"]["evt-succ"]
        rt_evicted_1["workers"]["run-s2"] = w_s2
        q_ev1["status"] = "started"
        q_ev1["run_id"] = "run-s2"
        q_ev1["lease_owner"] = "run-s2"
        self.assertTrue(common.record_dispatch_retry_lineage_start(rt_evicted_1, q_ev1, w_s2))
        self.assertTrue(common.record_dispatch_retry_lineage_start(rt_evicted_1, q_ev1, w_s2))
        self.assertEqual(q_ev1[common.DISPATCH_RETRY_LINEAGE_KEY]["retry_hop_count"], 1)

        w_s2["status"] = "retry_queued"
        q_ev1["status"] = "queued"
        q_ev1["retry_parent_run_id"] = "run-s2"
        self.assertTrue(common.record_dispatch_retry_lineage_requeue(rt_evicted_1, q_ev1, w_s2))
        rt_evicted_2 = copy.deepcopy(rt_evicted_1)
        rt_evicted_2["workers"].pop("run-s2")
        self.assertTrue(
            common.worker_retry_parent_matches_dispatch_lineage(
                rt_evicted_2,
                queue_record=q_ev1,
                task_id="TASK-1",
                task_generation=3,
                queue_event_id="evt-succ",
                parent_run_id="run-s2",
                expected_reason="review_ready_dispatch",
                forbidden_run_id="run-old",
            )
        )

        # Approval requeue (approval_parent_run_id) also validated
        rt_appr = copy.deepcopy(rt_evicted_2)
        q_appr = rt_appr["queue"]["events"]["evt-succ"]
        q_appr.pop("retry_parent_run_id", None)
        q_appr["approval_parent_run_id"] = "run-s2"
        self.assertTrue(
            common.worker_retry_parent_matches_dispatch_lineage(
                rt_appr,
                queue_record=q_appr,
                task_id="TASK-1",
                task_generation=3,
                queue_event_id="evt-succ",
                parent_run_id="run-s2",
                expected_reason="review_ready_dispatch",
            )
        )

        # Pre-upgrade present chain without dispatch_retry_lineage validates when intact, fails when evicted
        rt_pre = {
            "workers": {
                "run-p1": _make_worker("run-p1", status="retry_queued"),
                "run-p2": _make_worker("run-p2", status="retry_queued", parent_run_id="run-p1"),
            },
            "queue": {
                "events": {
                    "evt-succ": {
                        "event_id": "evt-succ",
                        "status": "queued",
                        "retry_parent_run_id": "run-p2",
                        "intent": {
                            "event_id": "evt-succ",
                            "task_id": "TASK-1",
                            "task_generation": 3,
                            "reason": "review_ready_dispatch",
                        },
                    }
                }
            },
        }
        self.assertTrue(
            common.worker_retry_parent_matches_dispatch_lineage(
                rt_pre,
                queue_record=rt_pre["queue"]["events"]["evt-succ"],
                task_id="TASK-1",
                task_generation=3,
                queue_event_id="evt-succ",
                parent_run_id="run-p2",
                expected_reason="review_ready_dispatch",
            )
        )
        rt_pre_evicted_parent = copy.deepcopy(rt_pre)
        rt_pre_evicted_parent["workers"].pop("run-p2")
        self.assertFalse(
            common.worker_retry_parent_matches_dispatch_lineage(
                rt_pre_evicted_parent,
                queue_record=rt_pre_evicted_parent["queue"]["events"]["evt-succ"],
                task_id="TASK-1",
                task_generation=3,
                queue_event_id="evt-succ",
                parent_run_id="run-p2",
                expected_reason="review_ready_dispatch",
            )
        )
        rt_pre_evicted_gp = copy.deepcopy(rt_pre)
        rt_pre_evicted_gp["workers"].pop("run-p1")
        self.assertFalse(
            common.worker_retry_parent_matches_dispatch_lineage(
                rt_pre_evicted_gp,
                queue_record=rt_pre_evicted_gp["queue"]["events"]["evt-succ"],
                task_id="TASK-1",
                task_generation=3,
                queue_event_id="evt-succ",
                parent_run_id="run-p2",
                expected_reason="review_ready_dispatch",
            )
        )

        # Fail-closed negatives
        neg_cases: list[tuple[str, Any]] = []

        def _mut_latest_run(d: dict[str, Any]) -> None:
            d["queue"]["events"]["evt-succ"][common.DISPATCH_RETRY_LINEAGE_KEY]["latest_run_id"] = "run-other"

        def _mut_latest_status(d: dict[str, Any]) -> None:
            d["queue"]["events"]["evt-succ"][common.DISPATCH_RETRY_LINEAGE_KEY]["latest_status"] = "started"

        def _mut_forbidden_root(d: dict[str, Any]) -> None:
            d["queue"]["events"]["evt-succ"][common.DISPATCH_RETRY_LINEAGE_KEY]["root_run_id"] = "run-old"
            d["queue"]["events"]["evt-succ"][common.DISPATCH_RETRY_LINEAGE_KEY]["latest_parent_run_id"] = "run-old"

        def _mut_forbidden_parent(d: dict[str, Any]) -> None:
            d["queue"]["events"]["evt-succ"][common.DISPATCH_RETRY_LINEAGE_KEY]["latest_parent_run_id"] = "run-old"

        def _mut_wrong_task(d: dict[str, Any]) -> None:
            d["queue"]["events"]["evt-succ"][common.DISPATCH_RETRY_LINEAGE_KEY]["task_id"] = "TASK-2"

        def _mut_wrong_gen(d: dict[str, Any]) -> None:
            d["queue"]["events"]["evt-succ"][common.DISPATCH_RETRY_LINEAGE_KEY]["task_generation"] = 4

        def _mut_wrong_queue(d: dict[str, Any]) -> None:
            d["queue"]["events"]["evt-succ"][common.DISPATCH_RETRY_LINEAGE_KEY]["queue_event_id"] = "evt-other"

        def _mut_wrong_reason(d: dict[str, Any]) -> None:
            d["queue"]["events"]["evt-succ"][common.DISPATCH_RETRY_LINEAGE_KEY]["root_reason"] = "owned_finalize_dispatch"

        def _mut_bad_hops(d: dict[str, Any]) -> None:
            d["queue"]["events"]["evt-succ"][common.DISPATCH_RETRY_LINEAGE_KEY]["retry_hop_count"] = 0

        def _mut_injected_receipt(d: dict[str, Any]) -> None:
            d["queue"]["events"]["evt-succ"][common.DISPATCH_RETRY_LINEAGE_KEY]["receipt_id"] = "rcpt-1"

        def _mut_conflicting_recovery_lineage(d: dict[str, Any]) -> None:
            d["queue"]["events"]["evt-succ"][common.RECOVERY_RETRY_LINEAGE_KEY] = {"schema_version": 1}

        def _mut_intent_receipt(d: dict[str, Any]) -> None:
            d["queue"]["events"]["evt-succ"]["intent"]["recovery_receipt_id"] = "rcpt-1"

        neg_cases = [
            ("tampered_latest_run_id", _mut_latest_run),
            ("tampered_latest_status", _mut_latest_status),
            ("forbidden_root_run_id", _mut_forbidden_root),
            ("forbidden_latest_parent_run_id", _mut_forbidden_parent),
            ("wrong_task_id", _mut_wrong_task),
            ("wrong_task_generation", _mut_wrong_gen),
            ("wrong_queue_event_id", _mut_wrong_queue),
            ("wrong_root_reason", _mut_wrong_reason),
            ("hop_count_mismatch", _mut_bad_hops),
            ("injected_receipt_id_key", _mut_injected_receipt),
            ("conflicting_recovery_retry_lineage", _mut_conflicting_recovery_lineage),
            ("recovery_receipt_on_intent", _mut_intent_receipt),
        ]
        for label, mutator in neg_cases:
            with self.subTest(dispatch_negative=label):
                bad_rt = copy.deepcopy(rt_evicted_2)
                mutator(bad_rt)
                self.assertFalse(
                    common.worker_retry_parent_matches_dispatch_lineage(
                        bad_rt,
                        queue_record=bad_rt["queue"]["events"]["evt-succ"],
                        task_id="TASK-1",
                        task_generation=3,
                        queue_event_id="evt-succ",
                        parent_run_id="run-s2",
                        expected_reason="review_ready_dispatch",
                        forbidden_run_id="run-old",
                        forbidden_queue_event_id="evt-old",
                        forbidden_receipt_id="rcpt-1",
                    )
                )

        # Present worker tampered to failed or wrong parent_run_id rejected despite valid lineage
        for label, mutator in (
            ("present_worker_failed", lambda d: d["workers"]["run-s1"].__setitem__("status", "failed")),
            ("present_worker_wrong_parent", lambda d: d["workers"]["run-s1"].__setitem__("parent_run_id", "run-forged")),
            ("present_worker_carrying_receipt", lambda d: d["workers"]["run-s1"].__setitem__("recovery_receipt_id", "rcpt-1")),
        ):
            with self.subTest(present_negative=label):
                bad_rt = copy.deepcopy(rt)
                mutator(bad_rt)
                self.assertFalse(
                    common.worker_retry_parent_matches_dispatch_lineage(
                        bad_rt,
                        queue_record=bad_rt["queue"]["events"]["evt-succ"],
                        task_id="TASK-1",
                        task_generation=3,
                        queue_event_id="evt-succ",
                        parent_run_id="run-s1",
                        expected_reason="review_ready_dispatch",
                    )
                )

        # Record functions reject recovery workers or records
        rec_worker = _make_worker("run-rec", status="retry_queued", receipt_id="rcpt-1")
        self.assertFalse(common.record_dispatch_retry_lineage_requeue(rt, q_record, rec_worker))
        self.assertFalse(common.record_dispatch_retry_lineage_start(rt, q_record, rec_worker))

    def test_mark_retry_lineage_requeued_from_started_unit(self) -> None:
        # 1. Recovery retry lineage: hop 0 evicted, hop 1 evicted, present retry_queued, and fail-closed negatives
        q_rec: dict[str, Any] = {
            "event_id": "evt-r",
            "status": "started",
            "run_id": "run-r1",
            "lease_owner": "run-r1",
            "recovery_receipt_id": "rcpt-r",
            "intent": {
                "event_id": "evt-r",
                "task_id": "TASK-1",
                "task_generation": 1,
                "reason": "owned_in_progress_dispatch",
                "recovery_receipt_id": "rcpt-r",
            },
        }
        w_r1 = {
            "run_id": "run-r1",
            "task_id": "TASK-1",
            "task_generation": 1,
            "queue_event_id": "evt-r",
            "recovery_receipt_id": "rcpt-r",
            "status": "running",
            "request_snapshot": {
                "task_id": "TASK-1",
                "task_generation": 1,
                "reason": "owned_in_progress_dispatch",
                "metadata": {"task_id": "TASK-1", "task_generation": 1, "queue_event_id": "evt-r", "recovery_receipt_id": "rcpt-r"},
            },
        }
        rt_r: dict[str, Any] = {"workers": {"run-r1": w_r1}, "queue": {"events": {"evt-r": q_rec}}}
        self.assertTrue(common.record_recovery_retry_lineage_start(rt_r, q_rec, w_r1))

        # Evicted hop 0: started -> retry_queued
        rt_r_ev0 = copy.deepcopy(rt_r)
        rt_r_ev0["workers"].pop("run-r1")
        q_r_ev0 = rt_r_ev0["queue"]["events"]["evt-r"]
        self.assertTrue(common.mark_recovery_retry_lineage_requeued_from_started(rt_r_ev0, q_r_ev0, run_id="run-r1"))
        self.assertEqual(q_r_ev0[common.RECOVERY_RETRY_LINEAGE_KEY]["latest_status"], "retry_queued")
        # Already retry_queued -> rejected
        self.assertFalse(common.mark_recovery_retry_lineage_requeued_from_started(rt_r_ev0, q_r_ev0, run_id="run-r1"))

        # Present retry_queued hop 0 -> ok; tampered failed present -> rejected
        rt_r_pres = copy.deepcopy(rt_r)
        rt_r_pres["workers"]["run-r1"]["status"] = "retry_queued"
        self.assertTrue(common.mark_recovery_retry_lineage_requeued_from_started(rt_r_pres, rt_r_pres["queue"]["events"]["evt-r"], run_id="run-r1"))
        rt_r_bad = copy.deepcopy(rt_r)
        rt_r_bad["workers"]["run-r1"]["status"] = "failed"
        self.assertFalse(common.mark_recovery_retry_lineage_requeued_from_started(rt_r_bad, rt_r_bad["queue"]["events"]["evt-r"], run_id="run-r1"))

        # Hop 1 evicted with root still present as retry_queued -> ok; run_id mismatch / missing lineage / cross-lineage -> rejected
        w_r1["status"] = "retry_queued"
        q_rec["retry_parent_run_id"] = "run-r1"
        self.assertTrue(common.record_recovery_retry_lineage_requeue(rt_r, q_rec, w_r1))
        w_r2 = {
            **w_r1,
            "run_id": "run-r2",
            "status": "running",
            "parent_run_id": "run-r1",
        }
        rt_r["workers"]["run-r2"] = w_r2
        q_rec["run_id"] = "run-r2"
        q_rec["lease_owner"] = "run-r2"
        self.assertTrue(common.record_recovery_retry_lineage_start(rt_r, q_rec, w_r2))
        rt_r_ev1 = copy.deepcopy(rt_r)
        rt_r_ev1["workers"].pop("run-r2")
        q_r_ev1 = rt_r_ev1["queue"]["events"]["evt-r"]
        self.assertFalse(common.mark_recovery_retry_lineage_requeued_from_started(rt_r_ev1, q_r_ev1, run_id="run-other"))
        self.assertTrue(common.mark_recovery_retry_lineage_requeued_from_started(rt_r_ev1, q_r_ev1, run_id="run-r2"))
        self.assertEqual(q_r_ev1[common.RECOVERY_RETRY_LINEAGE_KEY]["latest_status"], "retry_queued")
        self.assertEqual(q_r_ev1[common.RECOVERY_RETRY_LINEAGE_KEY]["retry_hop_count"], 1)

        # Missing lineage / conflicting dispatch_retry_lineage rejected
        q_no_lin = copy.deepcopy(q_rec)
        q_no_lin.pop(common.RECOVERY_RETRY_LINEAGE_KEY)
        self.assertFalse(common.mark_recovery_retry_lineage_requeued_from_started(rt_r_ev1, q_no_lin, run_id="run-r2"))
        q_cross = copy.deepcopy(q_rec)
        q_cross[common.DISPATCH_RETRY_LINEAGE_KEY] = {"schema_version": 1}
        self.assertFalse(common.mark_recovery_retry_lineage_requeued_from_started(rt_r_ev1, q_cross, run_id="run-r2"))

        # 2. Dispatch retry lineage: hop 0 evicted, hop 1 evicted, present retry_queued, and fail-closed negatives
        q_disp: dict[str, Any] = {
            "event_id": "evt-d",
            "status": "started",
            "run_id": "run-d1",
            "lease_owner": "run-d1",
            "intent": {
                "event_id": "evt-d",
                "task_id": "TASK-1",
                "task_generation": 3,
                "reason": "review_ready_dispatch",
            },
        }
        w_d1 = {
            "run_id": "run-d1",
            "task_id": "TASK-1",
            "task_generation": 3,
            "queue_event_id": "evt-d",
            "status": "running",
            "request_snapshot": {
                "task_id": "TASK-1",
                "task_generation": 3,
                "reason": "review_ready_dispatch",
                "metadata": {"task_id": "TASK-1", "task_generation": 3, "queue_event_id": "evt-d"},
            },
        }
        rt_d: dict[str, Any] = {"workers": {"run-d1": w_d1}, "queue": {"events": {"evt-d": q_disp}}}
        self.assertTrue(common.record_dispatch_retry_lineage_start(rt_d, q_disp, w_d1))

        rt_d_ev0 = copy.deepcopy(rt_d)
        rt_d_ev0["workers"].pop("run-d1")
        q_d_ev0 = rt_d_ev0["queue"]["events"]["evt-d"]
        self.assertTrue(common.mark_dispatch_retry_lineage_requeued_from_started(rt_d_ev0, q_d_ev0, run_id="run-d1"))
        self.assertEqual(q_d_ev0[common.DISPATCH_RETRY_LINEAGE_KEY]["latest_status"], "retry_queued")
        self.assertFalse(common.mark_dispatch_retry_lineage_requeued_from_started(rt_d_ev0, q_d_ev0, run_id="run-d1"))

        rt_d_bad = copy.deepcopy(rt_d)
        rt_d_bad["workers"]["run-d1"]["status"] = "failed"
        self.assertFalse(common.mark_dispatch_retry_lineage_requeued_from_started(rt_d_bad, rt_d_bad["queue"]["events"]["evt-d"], run_id="run-d1"))

        w_d1["status"] = "retry_queued"
        q_disp["retry_parent_run_id"] = "run-d1"
        self.assertTrue(common.record_dispatch_retry_lineage_requeue(rt_d, q_disp, w_d1))
        w_d2 = {
            **w_d1,
            "run_id": "run-d2",
            "status": "running",
            "parent_run_id": "run-d1",
        }
        rt_d["workers"]["run-d2"] = w_d2
        q_disp["run_id"] = "run-d2"
        q_disp["lease_owner"] = "run-d2"
        self.assertTrue(common.record_dispatch_retry_lineage_start(rt_d, q_disp, w_d2))
        rt_d_ev1 = copy.deepcopy(rt_d)
        rt_d_ev1["workers"].pop("run-d2")
        q_d_ev1 = rt_d_ev1["queue"]["events"]["evt-d"]
        self.assertFalse(common.mark_dispatch_retry_lineage_requeued_from_started(rt_d_ev1, q_d_ev1, run_id="run-wrong"))
        self.assertTrue(common.mark_dispatch_retry_lineage_requeued_from_started(rt_d_ev1, q_d_ev1, run_id="run-d2"))
        self.assertEqual(q_d_ev1[common.DISPATCH_RETRY_LINEAGE_KEY]["latest_status"], "retry_queued")
        self.assertEqual(q_d_ev1[common.DISPATCH_RETRY_LINEAGE_KEY]["retry_hop_count"], 1)

        q_d_cross = copy.deepcopy(q_disp)
        q_d_cross[common.RECOVERY_RETRY_LINEAGE_KEY] = {"schema_version": 1}
        self.assertFalse(common.mark_dispatch_retry_lineage_requeued_from_started(rt_d_ev1, q_d_cross, run_id="run-d2"))

    def test_has_unresolved_launch_reservation_for_candidate_same_run_and_winner_modes(self) -> None:
        base_state = {
            "supervisor": {
                "runtime_phase_reservations": {
                    "poll_workers_before_plan": {
                        "token": "poll-only",
                    },
                    "process_queue": {
                        "token": "pq-1",
                        "launch_intent": {
                            "task_id": "TASK-A",
                            "task_generation": 3,
                            "queue_event_id": "evt-a",
                            "recovery_receipt_id": "rcpt-a",
                            "event": {"event_id": "evt-a", "task_id": "TASK-A", "task_generation": 3},
                            "request_snapshot": {
                                "task_id": "TASK-A",
                                "task_generation": 3,
                                "metadata": {
                                    "task_generation": 3,
                                    "queue_event_id": "evt-a",
                                    "recovery_receipt_id": "rcpt-a",
                                },
                            },
                        },
                        "launch_receipt": {
                            "worker": {
                                "run_id": "old-run",
                                "task_id": "TASK-A",
                                "task_generation": 3,
                                "queue_event_id": "evt-a",
                                "recovery_receipt_id": "rcpt-a",
                                "parent_run_id": "unrelated-parent",
                            }
                        },
                    },
                }
            }
        }

        # Non-launch poll reservation alone never blocks.
        poll_only = {
            "supervisor": {
                "runtime_phase_reservations": {
                    "poll_workers_before_plan": {"token": "poll-only"},
                }
            }
        }
        self.assertFalse(
            common.has_unresolved_launch_reservation_for_candidate(
                poll_only,
                event_id="evt-a",
                task_id="TASK-A",
                run_id="old-run",
                receipt_id="rcpt-a",
                task_generation=3,
                same_run_only=False,
            )
        )
        self.assertFalse(
            common.has_unresolved_launch_reservation_for_candidate(
                poll_only,
                event_id="evt-a",
                task_id="TASK-A",
                run_id="old-run",
                receipt_id="rcpt-a",
                task_generation=3,
                same_run_only=True,
            )
        )

        # Unrelated task is never blocked in either mode.
        for same_run_only in (False, True):
            self.assertFalse(
                common.has_unresolved_launch_reservation_for_candidate(
                    base_state,
                    event_id="evt-b",
                    task_id="TASK-B",
                    run_id="run-b",
                    receipt_id="rcpt-b",
                    task_generation=1,
                    same_run_only=same_run_only,
                )
            )

        # Same-run candidate is blocked in both modes (and parent_run_id is NOT treated as reservation run_id).
        for same_run_only in (False, True):
            self.assertTrue(
                common.has_unresolved_launch_reservation_for_candidate(
                    base_state,
                    event_id="evt-a",
                    task_id="TASK-A",
                    run_id="old-run",
                    receipt_id="rcpt-a",
                    task_generation=3,
                    same_run_only=same_run_only,
                )
            )

        # Competing winner with distinct run_id is blocked when same_run_only=False,
        # but preserved when same_run_only=True.
        self.assertTrue(
            common.has_unresolved_launch_reservation_for_candidate(
                base_state,
                event_id="evt-a",
                task_id="TASK-A",
                run_id="run-winner",
                receipt_id="rcpt-a",
                task_generation=3,
                same_run_only=False,
            )
        )
        self.assertFalse(
            common.has_unresolved_launch_reservation_for_candidate(
                base_state,
                event_id="evt-a",
                task_id="TASK-A",
                run_id="run-winner",
                receipt_id="rcpt-a",
                task_generation=3,
                same_run_only=True,
            )
        )
        # parent_run_id does not trigger same-run match.
        self.assertFalse(
            common.has_unresolved_launch_reservation_for_candidate(
                base_state,
                event_id="evt-a",
                task_id="TASK-A",
                run_id="unrelated-parent",
                receipt_id="rcpt-a",
                task_generation=3,
                same_run_only=True,
            )
        )

        # Run-id-less launch_receipt overlapping scope fails closed, without blocking unrelated TASK-B.
        runless_receipt_state = copy.deepcopy(base_state)
        del runless_receipt_state["supervisor"]["runtime_phase_reservations"]["process_queue"]["launch_receipt"]["worker"]["run_id"]
        self.assertTrue(
            common.has_unresolved_launch_reservation_for_candidate(
                runless_receipt_state,
                event_id="evt-a",
                task_id="TASK-A",
                run_id="run-winner",
                receipt_id="rcpt-a",
                task_generation=3,
                same_run_only=True,
            )
        )
        # Run-id-less launch_receipt with nested request_snapshot.metadata.run_id or intent run_id still fails closed.
        runless_nested = copy.deepcopy(runless_receipt_state)
        runless_nested["supervisor"]["runtime_phase_reservations"]["process_queue"]["launch_receipt"]["worker"][
            "request_snapshot"
        ] = {"metadata": {"run_id": "prior-run", "task_generation": 3}}
        self.assertTrue(
            common.has_unresolved_launch_reservation_for_candidate(
                runless_nested,
                event_id="evt-a",
                task_id="TASK-A",
                run_id="run-winner",
                receipt_id="rcpt-a",
                task_generation=3,
                same_run_only=True,
            )
        )
        runless_intent_nested = copy.deepcopy(runless_receipt_state)
        runless_intent_nested["supervisor"]["runtime_phase_reservations"]["process_queue"]["launch_intent"][
            "request_snapshot"
        ]["metadata"]["run_id"] = "prior-run"
        self.assertTrue(
            common.has_unresolved_launch_reservation_for_candidate(
                runless_intent_nested,
                event_id="evt-a",
                task_id="TASK-A",
                run_id="run-winner",
                receipt_id="rcpt-a",
                task_generation=3,
                same_run_only=True,
            )
        )
        # Conflicting run_id or malformed task_generation on launch_receipt fails closed while leaving TASK-B unblocked.
        conflicting_receipt_run = copy.deepcopy(base_state)
        conflicting_receipt_run["supervisor"]["runtime_phase_reservations"]["process_queue"]["launch_receipt"][
            "worker"
        ]["request_snapshot"] = {"metadata": {"run_id": "prior-run", "task_generation": 3}}
        self.assertTrue(
            common.has_unresolved_launch_reservation_for_candidate(
                conflicting_receipt_run,
                event_id="evt-a",
                task_id="TASK-A",
                run_id="run-winner",
                receipt_id="rcpt-a",
                task_generation=3,
                same_run_only=True,
            )
        )
        self.assertFalse(
            common.has_unresolved_launch_reservation_for_candidate(
                conflicting_receipt_run,
                event_id="evt-b",
                task_id="TASK-B",
                run_id="run-b",
                receipt_id="rcpt-b",
                task_generation=1,
                same_run_only=True,
            )
        )
        malformed_receipt_gen = copy.deepcopy(base_state)
        malformed_receipt_gen["supervisor"]["runtime_phase_reservations"]["process_queue"]["launch_receipt"][
            "worker"
        ]["task_generation"] = "bad"
        self.assertTrue(
            common.has_unresolved_launch_reservation_for_candidate(
                malformed_receipt_gen,
                event_id="evt-a",
                task_id="TASK-A",
                run_id="run-winner",
                receipt_id="rcpt-a",
                task_generation=3,
                same_run_only=True,
            )
        )
        self.assertFalse(
            common.has_unresolved_launch_reservation_for_candidate(
                runless_receipt_state,
                event_id="evt-b",
                task_id="TASK-B",
                run_id="run-b",
                receipt_id="rcpt-b",
                task_generation=1,
                same_run_only=True,
            )
        )

        # Malformed reservation fails closed.
        self.assertTrue(
            common.has_unresolved_launch_reservation_for_candidate(
                {"supervisor": {"runtime_phase_reservations": {"process_queue": "bad"}}},
                event_id="evt-a",
                task_id="TASK-A",
                run_id="run-winner",
                receipt_id="rcpt-a",
                task_generation=3,
                same_run_only=True,
            )
        )

        # Intent-only reservation (no launch_receipt, no run_ids) blocks matching scope
        # in both modes until superseded_launch_proof proves a distinct winner, while
        # leaving unrelated TASK-B unblocked.
        intent_only_state = copy.deepcopy(base_state)
        del intent_only_state["supervisor"]["runtime_phase_reservations"]["process_queue"]["launch_receipt"]
        for same_run_only in (False, True):
            for cand_run in ("old-run", "run-winner", ""):
                self.assertTrue(
                    common.has_unresolved_launch_reservation_for_candidate(
                        intent_only_state,
                        event_id="evt-a",
                        task_id="TASK-A",
                        run_id=cand_run,
                        receipt_id="rcpt-a",
                        task_generation=3,
                        same_run_only=same_run_only,
                    )
                )
            self.assertFalse(
                common.has_unresolved_launch_reservation_for_candidate(
                    intent_only_state,
                    event_id="evt-b",
                    task_id="TASK-B",
                    run_id="run-b",
                    receipt_id="rcpt-b",
                    task_generation=1,
                    same_run_only=same_run_only,
                )
            )

        # Lone run_id on launch_intent (request_snapshot.metadata.run_id or top-level run_id)
        # without launch_receipt or proof never bypasses the intent-only guard.
        for run_injector in (
            lambda li: li["request_snapshot"]["metadata"].__setitem__("run_id", "prior-run"),
            lambda li: li.__setitem__("run_id", "prior-run"),
        ):
            lone_run_intent_state = copy.deepcopy(intent_only_state)
            run_injector(
                lone_run_intent_state["supervisor"]["runtime_phase_reservations"]["process_queue"]["launch_intent"]
            )
            for cand_run in ("run-winner", "old-run", "prior-run"):
                self.assertTrue(
                    common.has_unresolved_launch_reservation_for_candidate(
                        lone_run_intent_state,
                        event_id="evt-a",
                        task_id="TASK-A",
                        run_id=cand_run,
                        receipt_id="rcpt-a",
                        task_generation=3,
                        same_run_only=True,
                    )
                )
            self.assertFalse(
                common.has_unresolved_launch_reservation_for_candidate(
                    lone_run_intent_state,
                    event_id="evt-b",
                    task_id="TASK-B",
                    run_id="run-b",
                    receipt_id="rcpt-b",
                    task_generation=1,
                    same_run_only=True,
                )
            )

        # Valid superseded_launch_proof allows ONLY the exact proven competing winner
        # under same_run_only=True and matching task_generation, while still blocking old-run,
        # third runs, empty run_id, mismatched receipt/event/generation, and same_run_only=False.
        proven_winner_state = copy.deepcopy(intent_only_state)
        proven_winner_state["supervisor"]["runtime_phase_reservations"]["process_queue"][
            "superseded_launch_proof"
        ] = {
            "worker_run_id": "old-run",
            "winning_run_id": "run-winner",
            "task_id": "TASK-A",
            "queue_event_id": "evt-a",
            "task_generation": 3,
            "recovery_receipt_id": "rcpt-a",
        }
        self.assertFalse(
            common.has_unresolved_launch_reservation_for_candidate(
                proven_winner_state,
                event_id="evt-a",
                task_id="TASK-A",
                run_id="run-winner",
                receipt_id="rcpt-a",
                task_generation=3,
                same_run_only=True,
            )
        )
        self.assertTrue(
            common.has_unresolved_launch_reservation_for_candidate(
                proven_winner_state,
                event_id="evt-a",
                task_id="TASK-A",
                run_id="run-winner",
                receipt_id="rcpt-a",
                task_generation=3,
                same_run_only=False,
            )
        )
        for blocked_run in ("old-run", "run-third", ""):
            self.assertTrue(
                common.has_unresolved_launch_reservation_for_candidate(
                    proven_winner_state,
                    event_id="evt-a",
                    task_id="TASK-A",
                    run_id=blocked_run,
                    receipt_id="rcpt-a",
                    task_generation=3,
                    same_run_only=True,
                )
            )
        self.assertTrue(
            common.has_unresolved_launch_reservation_for_candidate(
                proven_winner_state,
                event_id="evt-a",
                task_id="TASK-A",
                run_id="run-winner",
                receipt_id="rcpt-other",
                task_generation=3,
                same_run_only=True,
            )
        )
        # Missing, mismatched, or malformed candidate task_generation fails closed against valid proof.
        for bad_cand_gen in (None, 2, 0, "3", True):
            self.assertTrue(
                common.has_unresolved_launch_reservation_for_candidate(
                    proven_winner_state,
                    event_id="evt-a",
                    task_id="TASK-A",
                    run_id="run-winner",
                    receipt_id="rcpt-a",
                    task_generation=bad_cand_gen,
                    same_run_only=True,
                )
            )

        # Conflicting launch_intent.request_snapshot.metadata.run_id fails closed even with proof.
        conflicting_intent_run = copy.deepcopy(proven_winner_state)
        conflicting_intent_run["supervisor"]["runtime_phase_reservations"]["process_queue"]["launch_intent"][
            "request_snapshot"
        ]["metadata"]["run_id"] = "prior-run"
        self.assertTrue(
            common.has_unresolved_launch_reservation_for_candidate(
                conflicting_intent_run,
                event_id="evt-a",
                task_id="TASK-A",
                run_id="run-winner",
                receipt_id="rcpt-a",
                task_generation=3,
                same_run_only=True,
            )
        )

        # Mismatched, missing, or malformed task_generation in superseded_launch_proof or launch_intent fails closed.
        for intent_gen_mutator in (
            lambda li: li.__setitem__("task_generation", 2),
            lambda li: (li.__setitem__("task_generation", 2), li["event"].__setitem__("task_generation", 2), li["request_snapshot"].__setitem__("task_generation", 2), li["request_snapshot"]["metadata"].__setitem__("task_generation", 2)),
            lambda li: (li.pop("task_generation", None), li["event"].pop("task_generation", None), li["request_snapshot"].pop("task_generation", None), li["request_snapshot"]["metadata"].pop("task_generation", None)),
            lambda li: li.__setitem__("task_generation", "3"),
            lambda li: li["event"].__setitem__("task_generation", 2),
        ):
            bad_intent_state = copy.deepcopy(proven_winner_state)
            intent_gen_mutator(
                bad_intent_state["supervisor"]["runtime_phase_reservations"]["process_queue"]["launch_intent"]
            )
            self.assertTrue(
                common.has_unresolved_launch_reservation_for_candidate(
                    bad_intent_state,
                    event_id="evt-a",
                    task_id="TASK-A",
                    run_id="run-winner",
                    receipt_id="rcpt-a",
                    task_generation=3,
                    same_run_only=True,
                )
            )
        # Even if both launch_intent and proof say generation 2, candidate generation 3 is blocked.
        both_gen2 = copy.deepcopy(proven_winner_state)
        li2 = both_gen2["supervisor"]["runtime_phase_reservations"]["process_queue"]["launch_intent"]
        li2["task_generation"] = 2
        li2["event"]["task_generation"] = 2
        li2["request_snapshot"]["task_generation"] = 2
        li2["request_snapshot"]["metadata"]["task_generation"] = 2
        both_gen2["supervisor"]["runtime_phase_reservations"]["process_queue"]["superseded_launch_proof"][
            "task_generation"
        ] = 2
        self.assertTrue(
            common.has_unresolved_launch_reservation_for_candidate(
                both_gen2,
                event_id="evt-a",
                task_id="TASK-A",
                run_id="run-winner",
                receipt_id="rcpt-a",
                task_generation=3,
                same_run_only=True,
            )
        )

        # Malformed or conflicting superseded_launch_proof and run-id-less launch_receipt fail closed.
        for bad_proof in (
            "bad-proof",
            {
                "worker_run_id": "run-winner",
                "winning_run_id": "run-winner",
                "task_id": "TASK-A",
                "queue_event_id": "evt-a",
                "task_generation": 3,
                "recovery_receipt_id": "rcpt-a",
            },
            {
                "worker_run_id": "old-run",
                "winning_run_id": "run-winner",
                "task_id": "TASK-OTHER",
                "queue_event_id": "evt-a",
                "task_generation": 3,
                "recovery_receipt_id": "rcpt-a",
            },
            {
                "worker_run_id": "old-run",
                "winning_run_id": "run-winner",
                "task_id": "TASK-A",
                "queue_event_id": "evt-other",
                "task_generation": 3,
                "recovery_receipt_id": "rcpt-a",
            },
            {
                "worker_run_id": "old-run",
                "winning_run_id": "run-winner",
                "task_id": "TASK-A",
                "queue_event_id": "evt-a",
                "task_generation": 3,
                "recovery_receipt_id": "rcpt-other",
            },
            {
                "worker_run_id": "old-run",
                "winning_run_id": "run-winner",
                "task_id": "TASK-A",
                "queue_event_id": "evt-a",
                "task_generation": 2,
                "recovery_receipt_id": "rcpt-a",
            },
            {
                "worker_run_id": "old-run",
                "winning_run_id": "run-winner",
                "task_id": "TASK-A",
                "queue_event_id": "evt-a",
                "recovery_receipt_id": "rcpt-a",
            },
            {
                "worker_run_id": "old-run",
                "winning_run_id": "run-winner",
                "task_id": "TASK-A",
                "queue_event_id": "evt-a",
                "task_generation": 0,
                "recovery_receipt_id": "rcpt-a",
            },
            {
                "worker_run_id": "old-run",
                "winning_run_id": "run-winner",
                "task_id": "TASK-A",
                "queue_event_id": "evt-a",
                "task_generation": "3",
                "recovery_receipt_id": "rcpt-a",
            },
            {
                "worker_run_id": "old-run",
                "winning_run_id": "run-winner",
                "task_id": "TASK-A",
                "queue_event_id": "evt-a",
                "task_generation": True,
                "recovery_receipt_id": "rcpt-a",
            },
        ):
            bad_proof_state = copy.deepcopy(intent_only_state)
            bad_proof_state["supervisor"]["runtime_phase_reservations"]["process_queue"][
                "superseded_launch_proof"
            ] = bad_proof
            self.assertTrue(
                common.has_unresolved_launch_reservation_for_candidate(
                    bad_proof_state,
                    event_id="evt-a",
                    task_id="TASK-A",
                    run_id="run-winner",
                    receipt_id="rcpt-a",
                    task_generation=3,
                    same_run_only=True,
                )
            )

        runless_receipt_with_proof = copy.deepcopy(runless_receipt_state)
        runless_receipt_with_proof["supervisor"]["runtime_phase_reservations"]["process_queue"][
            "superseded_launch_proof"
        ] = copy.deepcopy(
            proven_winner_state["supervisor"]["runtime_phase_reservations"]["process_queue"][
                "superseded_launch_proof"
            ]
        )
        self.assertTrue(
            common.has_unresolved_launch_reservation_for_candidate(
                runless_receipt_with_proof,
                event_id="evt-a",
                task_id="TASK-A",
                run_id="run-winner",
                receipt_id="rcpt-a",
                task_generation=3,
                same_run_only=True,
            )
        )

        # Receipt or intent metadata conflicts (event_id / recovery_receipt_id) fail closed in same_run_only mode.
        for label, mutate_res in (
            (
                "launch_receipt_envelope_receipt_conflict",
                lambda res: res["launch_receipt"].__setitem__("recovery_receipt_id", "rcpt-other"),
            ),
            (
                "launch_receipt_meta_receipt_conflict",
                lambda res: res["launch_receipt"].__setitem__("metadata", {"recovery_receipt_id": "rcpt-other"}),
            ),
            (
                "launch_intent_meta_event_id_conflict",
                lambda res: res["launch_intent"].__setitem__("metadata", {"event_id": "evt-other"}),
            ),
            (
                "launch_receipt_worker_snap_meta_event_id_conflict",
                lambda res: res["launch_receipt"]["worker"].__setitem__(
                    "request_snapshot", {"metadata": {"event_id": "evt-other"}}
                ),
            ),
        ):
            with self.subTest(reservation_metadata_conflict=label):
                conflict_state = copy.deepcopy(base_state)
                mutate_res(conflict_state["supervisor"]["runtime_phase_reservations"]["process_queue"])
                self.assertTrue(
                    common.has_unresolved_launch_reservation_for_candidate(
                        conflict_state,
                        event_id="evt-a",
                        task_id="TASK-A",
                        run_id="run-winner",
                        receipt_id="rcpt-a",
                        task_generation=3,
                        same_run_only=True,
                    )
                )
