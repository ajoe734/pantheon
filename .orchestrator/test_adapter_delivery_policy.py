from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

THIS_DIR = Path(__file__).resolve().parent
if str(THIS_DIR) not in sys.path:
    sys.path.insert(0, str(THIS_DIR))

from adapters.base import DeliveryRequest
from adapters import claude_cli
from adapters.antigravity import AntigravityAdapter
from adapters.claude_cli import ClaudeCLIAdapter
from adapters.copilot_local import CopilotLocalAdapter
from adapters.codex import CodexAdapter


class AdapterDeliveryPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        # These are adapter command-shape tests.  The authoritative binding
        # itself is covered by test_status_command_runtime_pin; avoid copying a
        # full live runtime fixture into every provider-specific case.
        self._task_state_env = mock.patch(
            "common.task_state_store_runtime_env",
            return_value={
                "PANTHEON_TASK_STATE_STORE_MODE": "authoritative",
                "PANTHEON_TASK_STATE_EVENT_LOG": "/tmp/task-state-events-v2.jsonl",
            },
        )
        self._task_state_env.start()
        self._status_command_env = mock.patch(
            "common.status_command_runtime_env",
            return_value={
                "PANTHEON_COMMAND_ROOT": "/tmp/mock-command-root",
                "PANTHEON_COMMAND_RUNTIME_SHA": "mocksha",
            },
        )
        self._status_command_env.start()

    def tearDown(self) -> None:
        self._status_command_env.stop()
        self._task_state_env.stop()

    def test_codex_alias_sets_agent_identity_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config = {
                "paths": {"status_file": str(root / "ai-status.json")},
                "agents": {
                    "codex2": {
                        "id": "codex2",
                        "display_name": "Codex2",
                        "provider": "codex2",
                        "adapter": "codex",
                    }
                },
                "providers": {
                    "codex2": {
                        "codex": {
                            "cli": "codex",
                            "api_key_env": "OPENAI_API_KEY_CODEX2",
                            "codex_home": "~/.codex2",
                        }
                    }
                },
            }
            request = DeliveryRequest(
                agent_id="codex2",
                provider="codex2",
                delivery_mode="codex",
                message="wake",
                task_id="T-REVIEW",
                reason="review_ready_dispatch",
                metadata={"execution_resources": ["pantheon-dev"]},
            )
            adapter = CodexAdapter(config=config, provider_capabilities={})
            fake_process = mock.Mock(pid=1234)

            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "OPENAI_API_KEY_CODEX2": "codex2-key",
                        "CODEX_THREAD_ID": "parent-thread",
                        "CODEX_SESSION_ID": "parent-session",
                    },
                    clear=False,
                ),
                mock.patch("adapters.codex.command_exists", return_value="codex"),
                mock.patch("adapters.codex.spawn_background_process", return_value=(fake_process, Path("/tmp/codex2.log"))) as spawn,
            ):
                result = adapter.deliver(request)

        self.assertTrue(result.ok)
        env = spawn.call_args.kwargs["env"]
        self.assertEqual(env["AI_NAME"], "Codex2")
        self.assertEqual(env["ORCH_AGENT_ID"], "codex2")
        self.assertEqual(env["ORCH_PROVIDER"], "codex2")
        self.assertEqual(env["ORCH_TASK_ID"], "T-REVIEW")
        self.assertEqual(env["ORCH_REASON"], "review_ready_dispatch")
        self.assertEqual(env["ORCH_TASK_EXECUTION_RESOURCES"], '["pantheon-dev"]')
        self.assertEqual(env["OPENAI_API_KEY"], "codex2-key")
        self.assertEqual(env["CODEX_HOME"], os.path.expanduser("~/.codex2"))
        self.assertNotIn("CODEX_THREAD_ID", env)
        self.assertNotIn("CODEX_SESSION_ID", env)

    def test_codex_forwards_configured_model_and_reasoning_effort(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config = {
                "paths": {"status_file": str(root / "ai-status.json")},
                "agents": {
                    "codex": {
                        "id": "codex",
                        "display_name": "Codex",
                        "provider": "codex",
                        "adapter": "codex",
                    }
                },
                "providers": {
                    "codex": {
                        "codex": {
                            "cli": "codex",
                            "model": "gpt-6-astra",
                            "model_reasoning_effort": "high",
                            "ask_for_approval": "never",
                            "sandbox_mode": "workspace-write",
                            "dangerously_bypass": True,
                        }
                    }
                },
            }
            request = DeliveryRequest(agent_id="codex", provider="codex", delivery_mode="codex", message="wake")
            adapter = CodexAdapter(config=config, provider_capabilities={})
            fake_process = mock.Mock(pid=1234)

            with (
                mock.patch("adapters.codex.command_exists", return_value="codex"),
                mock.patch("adapters.codex.spawn_background_process", return_value=(fake_process, root / "codex.log")),
            ):
                result = adapter.deliver(request)

        self.assertTrue(result.ok)
        self.assertEqual(result.command[result.command.index("--model") + 1], "gpt-6-astra")
        self.assertEqual(
            result.command[result.command.index("model_reasoning_effort=\"high\"")],
            'model_reasoning_effort="high"',
        )
        self.assertIn('approval_policy="never"', result.command)
        self.assertFalse([arg for arg in result.command if arg.startswith("ask_for_approval")])
        self.assertEqual(result.command[result.command.index("-s") + 1], "workspace-write")
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", result.command)

    def test_codex_without_api_key_env_does_not_inherit_parent_openai_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config = {
                "paths": {"status_file": str(root / "ai-status.json")},
                "agents": {
                    "codex2": {
                        "id": "codex2",
                        "display_name": "Codex2",
                        "provider": "codex2",
                        "adapter": "codex",
                    }
                },
                "providers": {
                    "codex2": {
                        "codex": {
                            "cli": "codex",
                            "codex_home": "~/.codex2",
                        }
                    }
                },
            }
            request = DeliveryRequest(agent_id="codex2", provider="codex2", delivery_mode="codex", message="wake")
            adapter = CodexAdapter(config=config, provider_capabilities={})
            fake_process = mock.Mock(pid=1234)

            with (
                mock.patch.dict(os.environ, {"OPENAI_API_KEY": "parent-key", "CODEX_THREAD_ID": "parent-thread"}, clear=False),
                mock.patch("adapters.codex.command_exists", return_value="codex"),
                mock.patch("adapters.codex.spawn_background_process", return_value=(fake_process, Path("/tmp/codex2.log"))) as spawn,
            ):
                result = adapter.deliver(request)

        self.assertTrue(result.ok)
        env = spawn.call_args.kwargs["env"]
        self.assertEqual(env["CODEX_HOME"], os.path.expanduser("~/.codex2"))
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertNotIn("CODEX_THREAD_ID", env)

    def test_codex_uses_request_workspace_and_status_root_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            workspace = root / "worktree"
            status_root = root / "status-root"
            config = {
                "paths": {"status_file": str(status_root / "ai-status.json")},
                "agents": {"codex": {"id": "codex", "display_name": "Codex", "provider": "codex", "adapter": "codex"}},
                "providers": {"codex": {"codex": {"cli": "codex"}}},
            }
            request = DeliveryRequest(
                agent_id="codex",
                provider="codex",
                delivery_mode="codex",
                message="wake",
                metadata={
                    "workspace_path": str(workspace),
                    "status_root": str(status_root),
                },
            )
            adapter = CodexAdapter(config=config, provider_capabilities={})
            fake_process = mock.Mock(pid=1234)

            with (
                mock.patch("adapters.codex.command_exists", return_value="codex"),
                mock.patch("adapters.codex.spawn_background_process", return_value=(fake_process, root / "codex.log")) as spawn,
            ):
                result = adapter.deliver(request)

        self.assertTrue(result.ok)
        self.assertEqual(result.command[result.command.index("-C") + 1], str(workspace))
        self.assertEqual(spawn.call_args.kwargs["cwd"], workspace)
        env = spawn.call_args.kwargs["env"]
        self.assertEqual(env["PANTHEON_WORKTREE_ROOT"], str(workspace))
        self.assertEqual(env["PANTHEON_STATUS_ROOT"], str(status_root))
        self.assertEqual(env["ORCH_WORKSPACE_PATH"], str(workspace))

    def test_codex_resolves_relative_configured_cli_before_spawning(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            workspace = root / "worktree"
            workspace.mkdir()
            cli = root / ".orchestrator" / "bin" / "codex"
            cli.parent.mkdir(parents=True)
            cli.write_text("#!/usr/bin/env bash\nexit 0\n")
            cli.chmod(0o755)
            config = {
                "paths": {"status_file": str(root / "ai-status.json")},
                "agents": {"codex": {"id": "codex", "display_name": "Codex", "provider": "codex", "adapter": "codex"}},
                "providers": {"codex": {"codex": {"cli": ".orchestrator/bin/codex"}}},
            }
            request = DeliveryRequest(
                agent_id="codex",
                provider="codex",
                delivery_mode="codex",
                message="wake",
                metadata={"workspace_path": str(workspace)},
            )
            adapter = CodexAdapter(config=config, provider_capabilities={})
            fake_process = mock.Mock(pid=1234)
            previous_cwd = Path.cwd()

            try:
                os.chdir(root)
                with mock.patch(
                    "adapters.codex.spawn_background_process",
                    return_value=(fake_process, root / "codex.log"),
                ):
                    result = adapter.deliver(request)
            finally:
                os.chdir(previous_cwd)

        self.assertTrue(result.ok)
        self.assertEqual(result.command[0], str(cli))
        self.assertEqual(result.command[result.command.index("-C") + 1], str(workspace))

    def test_claude_unavailable_fails_closed(self) -> None:
        config = {
            "providers": {
                "claude": {
                    "runtime": {"cli": "claude"},
                }
            }
        }
        request = DeliveryRequest(agent_id="claude", provider="claude", delivery_mode="claude_cli", message="wake")
        adapter = ClaudeCLIAdapter(config=config, provider_capabilities={})
        with (
            mock.patch("adapters.claude_cli._configured_claude_cli", return_value=None),
            mock.patch("adapters.claude_cli._claude_auth_ready", return_value=False),
        ):
            result = adapter.deliver(request)
        self.assertFalse(result.ok)
        self.assertFalse(result.manual_confirmation_required)
        self.assertEqual(result.mode, "claude_cli")

    def test_claude_adapter_preserves_account_fallback_for_auth_locking(self) -> None:
        config = {
            "providers": {
                "claude2": {
                    "account": "claude2",
                    "runtime": {"cli": "claude"},
                }
            }
        }
        with mock.patch.object(claude_cli, "shared_claude_auth_ready", return_value=True) as auth_ready:
            self.assertTrue(
                claude_cli._claude_auth_ready(
                    "claude",
                    env={"HOME": "/tmp/claude2"},
                    config=config,
                    provider_id="claude2",
                )
            )

        self.assertEqual(auth_ready.call_args.kwargs["account_lock_key"], "claude2")
        self.assertNotIn("auth_status_payload", auth_ready.call_args.kwargs)

    def test_claude_temporary_auth_result_reaches_launcher_without_spawn(self) -> None:
        from common import ClaudeAuthRetry
        adapter = ClaudeCLIAdapter(config={"agents": {"claude": {"id": "claude", "provider": "claude"}}}, provider_capabilities={})
        request = DeliveryRequest(agent_id="claude", provider="claude", delivery_mode="claude_cli", message="wake")
        retry = ClaudeAuthRetry("Claude OAuth refresh temporarily unavailable (HTTP 429).", retry_after="120")
        with (
            mock.patch("adapters.claude_cli._configured_claude_cli", return_value="synthetic-cli"),
            mock.patch("adapters.claude_cli._claude_auth_ready", side_effect=retry),
            mock.patch("adapters.claude_cli.spawn_background_process") as spawn,
        ):
            capability = adapter.capability("claude")
            result = adapter.deliver(request)
        self.assertFalse(capability.can_auto_deliver)
        self.assertFalse(result.ok)
        self.assertFalse(result.manual_confirmation_required)
        self.assertEqual(result.metadata["auth_probe"]["status"], "auth_retry_after")
        self.assertEqual(result.metadata["auth_probe"]["retry_at"], retry.retry_at)
        spawn.assert_not_called()

    def test_repository_claude_providers_disable_background_tasks_in_child_env(self) -> None:
        config = json.loads((THIS_DIR / "config.json").read_text(encoding="utf-8"))

        for provider_id in ("claude", "claude2"):
            with self.subTest(provider=provider_id):
                request = DeliveryRequest(
                    agent_id=provider_id,
                    provider=provider_id,
                    delivery_mode="claude_cli",
                    message="wake",
                )
                adapter = ClaudeCLIAdapter(config=config, provider_capabilities={})
                fake_process = mock.Mock(pid=1234)
                with (
                    mock.patch.dict(
                        os.environ,
                        {"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "0"},
                        clear=False,
                    ),
                    mock.patch(
                        "adapters.claude_cli._configured_claude_cli",
                        return_value=".orchestrator/bin/claude",
                    ),
                    mock.patch(
                        "adapters.claude_cli._claude_auth_ready", return_value=True
                    ),
                    mock.patch(
                        "adapters.claude_cli.spawn_background_process",
                        return_value=(fake_process, Path(f"/tmp/{provider_id}.log")),
                    ) as spawn,
                ):
                    result = adapter.deliver(request)

                self.assertTrue(result.ok)
                env = spawn.call_args.kwargs["env"]
                self.assertEqual(env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"], "1")
                expected_dir = (
                    "~/.claude1" if provider_id == "claude" else "~/.claude2"
                )
                self.assertEqual(env["CLAUDE_CONFIG_DIR"], os.path.expanduser(expected_dir))

    def test_claude_alias_uses_provider_specific_home_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            gh_config = root / ".config" / "gh"
            gh_config.mkdir(parents=True)
            config = {
                "agents": {
                    "claude2": {
                        "id": "claude2",
                        "display_name": "Claude2",
                        "provider": "claude2",
                        "adapter": "claude_cli",
                    }
                },
                "paths": {
                    "status_file": "ai-status.json",
                    "claude_mcp_config": ".orchestrator/claude-approval-broker.mcp.json",
                },
                "providers": {
                    "claude2": {
                        "runtime": {
                            "cli": ".orchestrator/bin/claude",
                            "home": "~/.claude2",
                            "output_format": "stream-json",
                            "include_hook_events": True,
                        },
                    }
                },
            }
            request = DeliveryRequest(agent_id="claude2", provider="claude2", delivery_mode="claude_cli", message="wake")
            adapter = ClaudeCLIAdapter(
                config=config,
                provider_capabilities={"providers": {"claude": {"supports_auto_approve": True}}},
            )
            fake_process = mock.Mock(pid=1234)
            with (
                mock.patch.dict(os.environ, {"HOME": str(root), "XDG_CONFIG_HOME": str(root / ".config")}, clear=False),
                mock.patch("adapters.claude_cli._configured_claude_cli", return_value=".orchestrator/bin/claude"),
                mock.patch("adapters.claude_cli._claude_auth_ready", return_value=True),
                mock.patch(
                    "adapters.claude_cli.spawn_background_process",
                    return_value=(fake_process, Path("/tmp/claude2.log")),
                ) as spawn,
            ):
                os.environ.pop("GH_CONFIG_DIR", None)
                result = adapter.deliver(request)

        self.assertTrue(result.ok)
        env = spawn.call_args.kwargs["env"]
        # worker_commit.py derives the per-agent Git author from AI_NAME; without
        # it Claude commits fall back to the shared checkout's user.name.
        self.assertEqual(env["AI_NAME"], "Claude2")
        self.assertEqual(env["HOME"], str(root / ".claude2"))
        self.assertEqual(env["GH_CONFIG_DIR"], str(gh_config))
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(env["GIT_CONFIG_COUNT"], "1")
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "credential.https://github.com.helper")
        self.assertEqual(env["GIT_CONFIG_VALUE_0"], "!gh auth git-credential")
        self.assertEqual(env["ORCH_PROVIDER"], "claude2")
        self.assertIn("--permission-mode", result.command)

    def test_claude_runtime_loads_oauth_token_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            token_file = root / "claude-token"
            token_file.write_text("sk-ant-oat01-test-token\n", encoding="utf-8")
            config = {
                "paths": {"status_file": str(root / "ai-status.json")},
                "providers": {
                    "claude": {
                        "runtime": {
                            "cli": ".orchestrator/bin/claude",
                            "oauth_token_file": str(token_file),
                            "output_format": "stream-json",
                            "include_hook_events": True,
                        },
                    }
                },
            }
            request = DeliveryRequest(agent_id="claude", provider="claude", delivery_mode="claude_cli", message="wake")
            adapter = ClaudeCLIAdapter(config=config, provider_capabilities={"providers": {"claude": {"supports_auto_approve": True}}})
            fake_process = mock.Mock(pid=1234)

            with (
                mock.patch("adapters.claude_cli._configured_claude_cli", return_value=".orchestrator/bin/claude"),
                mock.patch("adapters.claude_cli._claude_auth_ready", return_value=True),
                mock.patch("adapters.claude_cli.spawn_background_process", return_value=(fake_process, root / "claude.log")) as spawn,
            ):
                result = adapter.deliver(request)

        self.assertTrue(result.ok)
        env = spawn.call_args.kwargs["env"]
        self.assertEqual(env["CLAUDE_CODE_OAUTH_TOKEN"], "sk-ant-oat01-test-token")

    def test_claude_runtime_passes_model_and_effort_when_configured(self) -> None:
        config = {
            "paths": {"status_file": "ai-status.json"},
            "providers": {
                "claude": {
                    "runtime": {
                        "cli": ".orchestrator/bin/claude",
                        "output_format": "stream-json",
                        "include_hook_events": True,
                        "model": "sonnet",
                        "effort": "medium",
                    },
                }
            },
        }
        request = DeliveryRequest(agent_id="claude", provider="claude", delivery_mode="claude_cli", message="wake")
        adapter = ClaudeCLIAdapter(config=config, provider_capabilities={"providers": {"claude": {"supports_auto_approve": True}}})
        fake_process = mock.Mock(pid=1234)

        with (
            mock.patch("adapters.claude_cli._configured_claude_cli", return_value=".orchestrator/bin/claude"),
            mock.patch("adapters.claude_cli._claude_auth_ready", return_value=True),
            mock.patch("adapters.claude_cli.spawn_background_process", return_value=(fake_process, Path("/tmp/claude.log"))),
        ):
            result = adapter.deliver(request)

        self.assertTrue(result.ok)
        self.assertIn("--model", result.command)
        self.assertEqual(result.command[result.command.index("--model") + 1], "sonnet")
        self.assertIn("--effort", result.command)
        self.assertEqual(result.command[result.command.index("--effort") + 1], "medium")

    def test_claude_runtime_uses_explicit_promoted_worker_settings(self) -> None:
        config = {
            "paths": {"status_file": "ai-status.json"},
            "providers": {
                "claude": {
                    "runtime": {
                        "cli": ".orchestrator/bin/claude",
                        "output_format": "stream-json",
                    },
                }
            },
        }
        request = DeliveryRequest(
            agent_id="claude",
            provider="claude",
            delivery_mode="claude_cli",
            message="wake",
        )
        adapter = ClaudeCLIAdapter(config=config, provider_capabilities={})
        fake_process = mock.Mock(pid=1234)

        with (
            mock.patch(
                "adapters.claude_cli._configured_claude_cli",
                return_value=".orchestrator/bin/claude",
            ),
            mock.patch("adapters.claude_cli._claude_auth_ready", return_value=True),
            mock.patch(
                "adapters.claude_cli.spawn_background_process",
                return_value=(fake_process, Path("/tmp/claude.log")),
            ),
        ):
            result = adapter.deliver(request)

        self.assertTrue(result.ok)
        source_index = result.command.index("--setting-sources")
        self.assertEqual(result.command[source_index + 1], "user")
        settings_index = result.command.index("--settings")
        settings = json.loads(result.command[settings_index + 1])
        hook_commands = [
            hook["command"]
            for event_entries in settings["hooks"].values()
            for entry in event_entries
            for hook in entry["hooks"]
        ]
        self.assertTrue(hook_commands)
        self.assertTrue(
            all("${PANTHEON_COMMAND_ROOT:-" in command for command in hook_commands)
        )
        self.assertTrue(
            all("/home/lupin/pantheon/.orchestrator" not in command for command in hook_commands)
        )

    def test_claude_runtime_auto_permission_does_not_require_retired_provider_cache(self) -> None:
        config = {
            "paths": {"status_file": "ai-status.json"},
            "providers": {
                "claude": {
                    "runtime": {
                        "cli": ".orchestrator/bin/claude",
                        "output_format": "stream-json",
                        "enable_auto_mode_if_supported": True,
                        "auto_permission_mode": "auto",
                        "permission_mode": "acceptEdits",
                    },
                }
            },
        }
        request = DeliveryRequest(
            agent_id="claude",
            provider="claude",
            delivery_mode="claude_cli",
            message="wake",
        )
        adapter = ClaudeCLIAdapter(config=config, provider_capabilities={})
        fake_process = mock.Mock(pid=1234)

        with (
            mock.patch(
                "adapters.claude_cli._configured_claude_cli",
                return_value=".orchestrator/bin/claude",
            ),
            mock.patch("adapters.claude_cli._claude_auth_ready", return_value=True),
            mock.patch(
                "adapters.claude_cli.spawn_background_process",
                return_value=(fake_process, Path("/tmp/claude.log")),
            ),
        ):
            result = adapter.deliver(request)

        self.assertTrue(result.ok)
        permission_index = result.command.index("--permission-mode")
        self.assertEqual(result.command[permission_index + 1], "auto")

    def test_claude_runtime_adds_supervisor_issued_status_and_command_roots(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            status_root = root / "status-root"
            command_root = root / "command-runtime"
            config = {
                "paths": {"status_file": str(status_root / "ai-status.json")},
                "providers": {
                    "claude": {
                        "runtime": {
                            "cli": ".orchestrator/bin/claude",
                            "output_format": "stream-json",
                        },
                    }
                },
            }
            request = DeliveryRequest(
                agent_id="claude",
                provider="claude",
                delivery_mode="claude_cli",
                message="wake",
                metadata={
                    "status_root": str(status_root),
                    "status_command_runtime": {"command_root": str(command_root)},
                },
            )
            adapter = ClaudeCLIAdapter(config=config, provider_capabilities={})
            fake_process = mock.Mock(pid=1234)

            with (
                mock.patch(
                    "adapters.claude_cli._configured_claude_cli",
                    return_value=".orchestrator/bin/claude",
                ),
                mock.patch("adapters.claude_cli._claude_auth_ready", return_value=True),
                mock.patch("adapters.claude_cli.delivery_runtime_env", return_value={}),
                mock.patch(
                    "adapters.claude_cli.spawn_background_process",
                    return_value=(fake_process, root / "claude.log"),
                ),
            ):
                result = adapter.deliver(request)

        self.assertTrue(result.ok)
        add_dirs = [
            result.command[index + 1]
            for index, value in enumerate(result.command)
            if value == "--add-dir"
        ]
        self.assertEqual(add_dirs, [str(status_root), str(command_root)])

    def test_claude_runtime_deduplicates_roots_and_ignores_task_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            status_root = root / "status-root"
            config = {
                "paths": {"status_file": str(status_root / "ai-status.json")},
                "providers": {
                    "claude": {
                        "runtime": {
                            "cli": ".orchestrator/bin/claude",
                            "output_format": "stream-json",
                        },
                    }
                },
            }
            request = DeliveryRequest(
                agent_id="claude",
                provider="claude",
                delivery_mode="claude_cli",
                message="wake",
                context_files=["task-controlled-relative-path"],
                metadata={
                    "status_root": str(status_root),
                    "status_command_runtime": {"command_root": str(status_root)},
                },
            )
            adapter = ClaudeCLIAdapter(config=config, provider_capabilities={})
            fake_process = mock.Mock(pid=1234)

            with (
                mock.patch(
                    "adapters.claude_cli._configured_claude_cli",
                    return_value=".orchestrator/bin/claude",
                ),
                mock.patch("adapters.claude_cli._claude_auth_ready", return_value=True),
                mock.patch("adapters.claude_cli.delivery_runtime_env", return_value={}),
                mock.patch(
                    "adapters.claude_cli.spawn_background_process",
                    return_value=(fake_process, root / "claude.log"),
                ),
            ):
                result = adapter.deliver(request)

        add_dirs = [
            result.command[index + 1]
            for index, value in enumerate(result.command)
            if value == "--add-dir"
        ]
        self.assertEqual(add_dirs, [str(status_root)])

    def test_claude_runtime_omits_model_and_effort_when_unset(self) -> None:
        config = {
            "paths": {"status_file": "ai-status.json"},
            "providers": {
                "claude": {
                    "runtime": {
                        "cli": ".orchestrator/bin/claude",
                        "output_format": "stream-json",
                        "include_hook_events": True,
                    },
                }
            },
        }
        request = DeliveryRequest(agent_id="claude", provider="claude", delivery_mode="claude_cli", message="wake")
        adapter = ClaudeCLIAdapter(config=config, provider_capabilities={"providers": {"claude": {"supports_auto_approve": True}}})
        fake_process = mock.Mock(pid=1234)

        with (
            mock.patch("adapters.claude_cli._configured_claude_cli", return_value=".orchestrator/bin/claude"),
            mock.patch("adapters.claude_cli._claude_auth_ready", return_value=True),
            mock.patch("adapters.claude_cli.spawn_background_process", return_value=(fake_process, Path("/tmp/claude.log"))),
        ):
            result = adapter.deliver(request)

        self.assertTrue(result.ok)
        self.assertNotIn("--model", result.command)
        self.assertNotIn("--effort", result.command)

    def test_antigravity_unavailable_fails_closed(self) -> None:
        config = {
            "agents": {"antigravity": {"id": "antigravity", "display_name": "Antigravity", "provider": "antigravity"}},
            "providers": {
                "antigravity": {
                    "antigravity": {"cli": "agy"},
                }
            },
        }
        request = DeliveryRequest(agent_id="antigravity", provider="antigravity", delivery_mode="antigravity", message="wake")
        adapter = AntigravityAdapter(config=config, provider_capabilities={})
        with mock.patch("adapters.antigravity.command_exists", return_value=None):
            result = adapter.deliver(request)
        self.assertFalse(result.ok)
        self.assertFalse(result.manual_confirmation_required)
        self.assertEqual(result.mode, "antigravity")

    def test_repository_agy_workers_load_runtime_completion_hook_for_old_worktrees(self) -> None:
        config = json.loads((THIS_DIR / "config.json").read_text())
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config["paths"]["status_file"] = str(root / "ai-status.json")
            for provider in ("antigravity", "antigravity2"):
                for task_id in ("T-COMPLETION", None):
                    with self.subTest(provider=provider, task_id=task_id):
                        request = DeliveryRequest(
                            agent_id=provider, provider=provider, delivery_mode="antigravity",
                            message="wake", task_id=task_id,
                            metadata={"workspace_path": str(root)},
                        )
                        with (
                            mock.patch("adapters.antigravity.command_exists", return_value="agy"),
                            mock.patch("adapters.antigravity._auth_ready", return_value=True),
                            mock.patch("adapters.antigravity.spawn_background_process",
                                       return_value=(mock.Mock(pid=1234), root / "agy.log")) as spawn,
                        ):
                            result = AntigravityAdapter(config=config, provider_capabilities={}).deliver(request)
                        self.assertTrue(result.ok)
                        dirs = [result.command[i + 1] for i, arg in enumerate(result.command) if arg == "--add-dir"]
                        expected = [str(root)] + ([str(THIS_DIR / "antigravity")] if task_id else [])
                        self.assertEqual(dirs, expected)
                        self.assertFalse((root / ".agents").exists())
                        env = spawn.call_args.kwargs["env"]
                        self.assertEqual(env["AGY_CLI_DISABLE_AUTO_UPDATE"], "true")
                        if task_id:
                            self.assertEqual(env["ORCH_TASK_ID"], task_id)

    def test_antigravity_alias_uses_provider_specific_home_and_identity_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            gh_config = root / ".config" / "gh"
            gh_config.mkdir(parents=True)
            config = {
                "paths": {"status_file": str(root / "ai-status.json")},
                "agents": {
                    "antigravity2": {
                        "id": "antigravity2",
                        "display_name": "Antigravity2",
                        "provider": "antigravity2",
                        "adapter": "antigravity",
                    }
                },
                "providers": {
                    "antigravity2": {
                        "delivery_mode": "antigravity",
                        "antigravity": {
                            "cli": "agy",
                            "config_home": str(root / "agy2-home"),
                            "include_directories": True,
                            "model": "gemini-2.5-flash-lite",
                            "print_timeout": "15m",
                            "env": {"GEMINI_API_KEY": "agy-key"},
                        },
                        "approval": {"dangerously_skip_permissions": True},
                    }
                },
            }
            request = DeliveryRequest(
                agent_id="antigravity2",
                provider="antigravity2",
                delivery_mode="antigravity",
                message="wake",
                task_id="T-AGY2",
                reason="owned_ready_dispatch",
                metadata={
                    "workspace_path": str(root / "task-worktree"),
                    "status_root": str(root / "supervisor-root"),
                },
            )
            adapter = AntigravityAdapter(config=config, provider_capabilities={})
            fake_process = mock.Mock(pid=1234)
            with (
                mock.patch.dict(os.environ, {"HOME": str(root), "XDG_CONFIG_HOME": str(root / ".config")}, clear=False),
                mock.patch("adapters.antigravity.command_exists", return_value="agy"),
                mock.patch("adapters.antigravity._auth_ready", return_value=True),
                mock.patch("adapters.antigravity.spawn_background_process", return_value=(fake_process, root / "agy2.log")) as spawn,
            ):
                os.environ.pop("GH_CONFIG_DIR", None)
                result = adapter.deliver(request)

        self.assertTrue(result.ok)
        self.assertEqual(result.target, "Antigravity2")
        self.assertIn("--model", result.command)
        self.assertEqual(result.command[result.command.index("--model") + 1], "gemini-2.5-flash-lite")
        self.assertIn("--output-format", result.command)
        self.assertEqual(result.command[result.command.index("--output-format") + 1], "stream-json")
        self.assertIn("--print-timeout", result.command)
        self.assertEqual(result.command[result.command.index("--print-timeout") + 1], "15m")
        self.assertIn("--dangerously-skip-permissions", result.command)
        self.assertIn("--add-dir", result.command)
        self.assertEqual(result.command[result.command.index("--add-dir") + 1], str(root / "task-worktree"))
        self.assertEqual(spawn.call_args.kwargs["cwd"], root / "task-worktree")
        env = spawn.call_args.kwargs["env"]
        self.assertEqual(env["AI_NAME"], "Antigravity2")
        self.assertEqual(env["ORCH_AGENT_ID"], "antigravity2")
        self.assertEqual(env["ORCH_PROVIDER"], "antigravity2")
        self.assertEqual(env["ANTIGRAVITY_HOME"], str(root / "agy2-home"))
        self.assertEqual(env["HOME"], str(root / "agy2-home"))
        self.assertEqual(env["GH_CONFIG_DIR"], str(gh_config))
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(env["GIT_CONFIG_COUNT"], "1")
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "credential.https://github.com.helper")
        self.assertEqual(env["GIT_CONFIG_VALUE_0"], "!gh auth git-credential")
        self.assertEqual(env["GEMINI_API_KEY"], "agy-key")
        self.assertEqual(env["ORCH_TASK_ID"], "T-AGY2")
        self.assertEqual(env["ORCH_REASON"], "owned_ready_dispatch")
        self.assertEqual(env["PANTHEON_STATUS_ROOT"], str(root / "supervisor-root"))

    def _rotation_config(self, root: Path) -> dict:
        return {
            "paths": {
                "status_file": str(root / "ai-status.json"),
                "state_file": str(root / ".orchestrator" / "state.json"),
            },
            "agents": {
                "antigravity": {
                    "id": "antigravity",
                    "display_name": "Antigravity",
                    "provider": "antigravity",
                    "adapter": "antigravity",
                }
            },
            "providers": {
                "antigravity": {
                    "delivery_mode": "antigravity",
                    "antigravity": {
                        "cli": "agy",
                        "model": "gemini-3.6-flash-low",
                        "print_timeout": "15m",
                    },
                    "model_rotation": {
                        "enabled": True,
                        "primary": "gemini-3.6-flash-low",
                        "fallback": "Claude Sonnet 4.6 (Thinking)",
                        "cooldown_seconds": 900,
                    },
                    "approval": {"dangerously_skip_permissions": True},
                }
            },
        }

    def _deliver_antigravity(self, config: dict, root: Path, provider: str = "antigravity"):
        request = DeliveryRequest(
            agent_id=provider,
            provider=provider,
            delivery_mode="antigravity",
            message="wake",
            metadata={"workspace_path": str(root / "task-worktree")},
        )
        adapter = AntigravityAdapter(config=config, provider_capabilities={})
        fake_process = mock.Mock(pid=4321)
        with (
            mock.patch("adapters.antigravity.command_exists", return_value="agy"),
            mock.patch("adapters.antigravity._auth_ready", return_value=True),
            mock.patch(
                "adapters.antigravity.spawn_background_process",
                return_value=(fake_process, root / "agy.log"),
            ) as spawn,
        ):
            result = adapter.deliver(request)
        return result, spawn

    def test_repository_agy_accounts_rotate_from_carbon_independently(self) -> None:
        import model_rotation

        config = json.loads((THIS_DIR / "config.json").read_text())
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config["paths"]["status_file"] = str(root / "ai-status.json")
            config["paths"]["state_file"] = str(root / "state.json")
            for provider in ("antigravity", "antigravity2"):
                for slot, model in (
                    (model_rotation.SLOT_PRIMARY, "gemini-pro-orchestrator"),
                    (model_rotation.SLOT_FALLBACK, "claude-sonnet-5-5-medium"),
                ):
                    with self.subTest(provider=provider, slot=slot):
                        if slot == model_rotation.SLOT_FALLBACK:
                            model_rotation.cool_slot(config, provider, model_rotation.SLOT_PRIMARY)
                        result, spawn = self._deliver_antigravity(config, root, provider)
                        self.assertTrue(result.ok)
                        command = spawn.call_args.args[0]
                        self.assertEqual(command.count("--model"), 1)
                        self.assertEqual(command[command.index("--model") + 1], model)
                        self.assertEqual(spawn.call_args.kwargs["env"]["ORCH_MODEL_ROTATION_SLOT"], slot)

    def test_antigravity_rotation_pins_available_primary_when_nothing_cooling(self) -> None:
        import model_rotation

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config = self._rotation_config(root)
            result, spawn = self._deliver_antigravity(config, root)

        self.assertTrue(result.ok)
        self.assertIn("--model", result.command)
        self.assertEqual(result.command[result.command.index("--model") + 1], "gemini-3.6-flash-low")
        self.assertEqual(spawn.call_args.kwargs["env"]["ORCH_MODEL_ROTATION_SLOT"], model_rotation.SLOT_PRIMARY)

    def test_antigravity_rotation_switches_to_fallback_when_primary_cooling(self) -> None:
        import model_rotation

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config = self._rotation_config(root)
            model_rotation.cool_slot(config, "antigravity", model_rotation.SLOT_PRIMARY)
            result, spawn = self._deliver_antigravity(config, root)

        self.assertTrue(result.ok)
        self.assertIn("--model", result.command)
        self.assertEqual(result.command[result.command.index("--model") + 1], "Claude Sonnet 4.6 (Thinking)")
        self.assertEqual(spawn.call_args.kwargs["env"]["ORCH_MODEL_ROTATION_SLOT"], model_rotation.SLOT_FALLBACK)

    def test_copilot_unavailable_fails_closed(self) -> None:
        config = {
            "providers": {
                "copilot": {
                    "local": {"cli": "copilot"},
                    "cloud": {"cli": "gh"},
                }
            }
        }
        request = DeliveryRequest(agent_id="copilot", provider="copilot", delivery_mode="copilot_local", message="wake")
        adapter = CopilotLocalAdapter(config=config, provider_capabilities={})
        with (
            mock.patch("adapters.copilot_local._configured_copilot_cli", return_value=None),
            mock.patch("adapters.copilot_local._copilot_auth_ready", return_value=False),
        ):
            result = adapter.deliver(request)
        self.assertFalse(result.ok)
        self.assertFalse(result.manual_confirmation_required)
        self.assertEqual(result.mode, "copilot_local")

    def test_copilot_local_sets_agent_identity_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config = {
                "paths": {"status_file": str(root / "ai-status.json")},
                "agents": {
                    "copilot": {
                        "id": "copilot",
                        "display_name": "Copilot",
                        "provider": "copilot",
                        "adapter": "copilot_local",
                    }
                },
                "providers": {"copilot": {"local": {"cli": "copilot"}}},
            }
            request = DeliveryRequest(
                agent_id="copilot", provider="copilot", delivery_mode="copilot_local", message="wake", task_id="T-1"
            )
            adapter = CopilotLocalAdapter(config=config, provider_capabilities={})
            fake_process = mock.Mock(pid=1234)
            with (
                mock.patch.dict(os.environ, {"GH_TOKEN": "test-token"}, clear=False),
                mock.patch("adapters.copilot_local._configured_copilot_cli", return_value="copilot"),
                mock.patch("adapters.copilot_local._copilot_auth_ready", return_value=True),
                mock.patch(
                    "adapters.copilot_local.spawn_background_process",
                    return_value=(fake_process, Path("/tmp/copilot.log")),
                ) as spawn,
            ):
                result = adapter.deliver(request)

        self.assertTrue(result.ok)
        env = spawn.call_args.kwargs["env"]
        self.assertEqual(env["AI_NAME"], "Copilot")
        self.assertEqual(env["ORCH_AGENT_ID"], "copilot")
        self.assertEqual(env["ORCH_TASK_ID"], "T-1")


    def test_provider_alias_environments_enable_git_credential_helper_without_mutation(self) -> None:
        import subprocess
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            gh_config = root / ".config" / "gh"
            gh_config.mkdir(parents=True)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            mock_gh = bin_dir / "gh"
            mock_gh.write_text(
                "#!/bin/sh\n"
                "if [ \"$1\" = \"auth\" ] && [ \"$2\" = \"git-credential\" ] && [ \"$3\" = \"get\" ]; then\n"
                "  echo \"username=adapter-test-user\"\n"
                "  echo \"password=adapter-test-token\"\n"
                "  exit 0\n"
                "fi\n"
                "exit 1\n",
                encoding="utf-8",
            )
            mock_gh.chmod(0o755)

            config = {
                "paths": {"status_file": str(root / "ai-status.json")},
                "agents": {
                    "claude2": {"id": "claude2", "provider": "claude2", "adapter": "claude_cli"},
                    "antigravity2": {"id": "antigravity2", "provider": "antigravity2", "adapter": "antigravity"},
                },
                "providers": {
                    "claude2": {
                        "claude": {"cli": "claude", "home": str(root / ".claude2")},
                    },
                    "antigravity2": {
                        "antigravity": {"cli": "agy", "home": str(root / "agy2-home")},
                    },
                },
            }

            # 1. Claude CLI adapter environment
            claude_adapter = ClaudeCLIAdapter(config=config, provider_capabilities={})
            fake_proc = mock.Mock(pid=1001)
            with (
                mock.patch.dict(os.environ, {"HOME": str(root)}, clear=False),
                mock.patch("adapters.claude_cli._configured_claude_cli", return_value="claude"),
                mock.patch("adapters.claude_cli._claude_auth_ready", return_value=True),
                mock.patch("adapters.claude_cli.spawn_background_process", return_value=(fake_proc, root / "claude.log")) as claude_spawn,
            ):
                os.environ.pop("GH_CONFIG_DIR", None)
                req = DeliveryRequest(agent_id="claude2", provider="claude2", delivery_mode="claude_cli", message="wake")
                self.assertTrue(claude_adapter.deliver(req).ok)

            claude_env = claude_spawn.call_args.kwargs["env"]
            claude_env["PATH"] = f"{bin_dir}:{os.environ.get('PATH', '')}"
            claude_env["GIT_CONFIG_GLOBAL"] = os.devnull
            claude_env["GIT_CONFIG_SYSTEM"] = os.devnull

            proc_c = subprocess.run(
                ["git", "credential", "fill"],
                input="protocol=https\nhost=github.com\n\n",
                capture_output=True,
                text=True,
                env=claude_env,
            )
            self.assertEqual(proc_c.returncode, 0, proc_c.stderr)
            self.assertIn("username=adapter-test-user", proc_c.stdout)
            # Verify no .gitconfig was created in alias home
            self.assertFalse((root / ".claude2" / ".gitconfig").exists())

            # 2. Antigravity adapter environment
            agy_adapter = AntigravityAdapter(config=config, provider_capabilities={})
            with (
                mock.patch.dict(os.environ, {"HOME": str(root)}, clear=False),
                mock.patch("adapters.antigravity.command_exists", return_value="agy"),
                mock.patch("adapters.antigravity._auth_ready", return_value=True),
                mock.patch("adapters.antigravity.spawn_background_process", return_value=(fake_proc, root / "agy.log")) as agy_spawn,
            ):
                os.environ.pop("GH_CONFIG_DIR", None)
                req = DeliveryRequest(agent_id="antigravity2", provider="antigravity2", delivery_mode="antigravity", message="wake")
                self.assertTrue(agy_adapter.deliver(req).ok)

            agy_env = agy_spawn.call_args.kwargs["env"]
            agy_env["PATH"] = f"{bin_dir}:{os.environ.get('PATH', '')}"
            agy_env["GIT_CONFIG_GLOBAL"] = os.devnull
            agy_env["GIT_CONFIG_SYSTEM"] = os.devnull

            proc_a = subprocess.run(
                ["git", "credential", "fill"],
                input="protocol=https\nhost=github.com\n\n",
                capture_output=True,
                text=True,
                env=agy_env,
            )
            self.assertEqual(proc_a.returncode, 0, proc_a.stderr)
            self.assertIn("username=adapter-test-user", proc_a.stdout)
            # Verify no .gitconfig was created in alias home
            self.assertFalse((root / "agy2-home" / ".gitconfig").exists())


if __name__ == "__main__":
    unittest.main()
