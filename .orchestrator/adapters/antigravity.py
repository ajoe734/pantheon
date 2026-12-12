from __future__ import annotations

import os
from pathlib import Path

import model_rotation
from adapters.base import BaseAdapter, DeliveryCapability, DeliveryRequest, DeliveryResult
from common import (
    agent_config_for,
    command_exists,
    delivery_runtime_env,
    delivery_workspace_root,
    new_runtime_id,
    preserve_github_cli_auth_env,
    runtime_log_path,
    spawn_background_process,
    worker_runtime_paths,
)


ANTIGRAVITY_OAUTH_TOKEN_REL = Path(".gemini") / "antigravity-cli" / "antigravity-oauth-token"


def _provider_key(config: dict | None, agent_id: str | None = None, provider_id: str | None = None) -> str:
    if provider_id:
        return str(provider_id).strip() or "antigravity"
    if agent_id:
        agent = agent_config_for(config or {}, agent_id)
        return str(agent.get("provider") or agent.get("id") or agent_id).strip() or "antigravity"
    return "antigravity"


def _provider_settings(config: dict | None = None, provider_id: str | None = None) -> dict:
    providers = (config or {}).get("providers", {}) or {}
    key = _provider_key(config, provider_id=provider_id)
    return providers.get(key) or providers.get("antigravity") or {}


def _provider_env(config: dict | None = None, provider_id: str | None = None) -> dict[str, str]:
    provider = _provider_settings(config, provider_id)
    env: dict[str, str] = {}
    for block_name in ("runtime", "antigravity"):
        block = provider.get(block_name, {}) or {}
        for key, value in (block.get("env", {}) or {}).items():
            if value is None:
                continue
            env[str(key)] = os.path.expanduser(str(value))
    return env


def _antigravity_home(config: dict | None = None, provider_id: str | None = None) -> Path:
    provider = _provider_settings(config, provider_id)
    runtime = provider.get("antigravity", {})
    home = str(runtime.get("config_home") or runtime.get("home") or "").strip()
    return Path(os.path.expanduser(home)) if home else Path.home()


def antigravity_cli_root(config: dict | None = None, provider_id: str | None = None) -> Path:
    """The Antigravity CLI state directory of one provider home."""
    return _antigravity_home(config, provider_id) / ANTIGRAVITY_OAUTH_TOKEN_REL.parent


def _oauth_token_path(config: dict | None = None, provider_id: str | None = None) -> Path:
    return _antigravity_home(config, provider_id) / ANTIGRAVITY_OAUTH_TOKEN_REL


def _configured_cli(config: dict | None = None, provider_id: str | None = None) -> str | None:
    provider = _provider_settings(config, provider_id)
    runtime = provider.get("antigravity", {})
    return command_exists(runtime.get("cli") or "agy")


def _auth_ready(config: dict | None = None, provider_id: str | None = None) -> bool:
    env = {**os.environ, **_provider_env(config, provider_id)}
    if env.get("GEMINI_API_KEY"):
        return True
    return _oauth_token_path(config, provider_id).exists()


def _apply_provider_home(spawn_env: dict[str, str], home: Path, base_env: dict[str, str]) -> None:
    if home == Path.home():
        return
    # Preserve the login account home before isolating HOME for an alias.  The
    # wrapper uses it to find the shared CLI installation without a
    # machine-specific path or platform-specific passwd lookup.
    spawn_env["PANTHEON_HOST_HOME"] = str(base_env.get("HOME") or Path.home())
    spawn_env["ANTIGRAVITY_HOME"] = str(home)
    spawn_env["HOME"] = str(home)


class AntigravityAdapter(BaseAdapter):
    name = "antigravity"

    def capability(self, agent_id: str) -> DeliveryCapability:
        provider_id = _provider_key(self.config, agent_id=agent_id)
        cli = _configured_cli(self.config, provider_id)
        auth_ready = _auth_ready(self.config, provider_id)
        supported = bool(cli and auth_ready)
        if cli and auth_ready:
            notes = "Uses the Antigravity CLI `agy --prompt`, local OAuth/API-key auth, and auto-approval mode."
        elif cli:
            notes = "Antigravity CLI (agy) is installed but not authenticated for non-interactive use."
        else:
            notes = "Antigravity CLI (agy) is not installed."
        return DeliveryCapability(
            adapter=self.name,
            supported=bool(cli),
            requires_manual_confirmation=False,
            can_auto_deliver=supported,
            can_auto_approve_edits=supported,
            delivery_mode="antigravity",
            verified="verified" if supported else ("partial" if cli else "unavailable"),
            host="Antigravity CLI",
            notes=notes,
        )

    def deliver(self, request: DeliveryRequest) -> DeliveryResult:
        provider_id = _provider_key(self.config, agent_id=request.agent_id, provider_id=request.provider)
        capability = self.capability(request.agent_id)
        if not capability.supported or not capability.can_auto_deliver:
            reason = capability.notes or "Antigravity auto-delivery is unavailable."
            return DeliveryResult(
                ok=False,
                adapter=self.name,
                mode="antigravity",
                target=agent_config_for(self.config, request.agent_id).get("display_name", request.agent_id),
                auto_delivered=False,
                manual_confirmation_required=False,
                error=reason,
                notes=reason,
            )

        provider = _provider_settings(self.config, provider_id)
        settings = provider.get("antigravity", {})
        approval = provider.get("approval", {})
        cli = _configured_cli(self.config, provider_id) or settings.get("cli") or "agy"
        agent_cfg = agent_config_for(self.config, request.agent_id)
        display_name = str(agent_cfg.get("display_name") or request.agent_id)
        workspace_root = delivery_workspace_root(self.config, request.metadata)

        command = [cli]
        model = str(settings.get("model") or "").strip()
        rotation = model_rotation.rotation_settings(self.config, provider_id)
        rotation_slot: str | None = None
        if rotation.get("enabled"):
            # Pick the model whose cooldown has expired. When both are cooling the
            # supervisor should not have dispatched at all, but fall back to the
            # primary slot defensively rather than dropping the wake-up.
            rotation_slot = model_rotation.active_slot(self.config, provider_id) or model_rotation.SLOT_PRIMARY
            slot_model = model_rotation.model_for_slot(rotation, rotation_slot)
            # An empty slot model means "use the CLI default model" (the primary
            # slot is typically left empty so Gemini stays the default).
            if slot_model:
                model = slot_model
        if model:
            command.extend(["--model", model])
        output_format = str(settings.get("output_format") or "stream-json").strip().lower()
        if output_format:
            command.extend(["--output-format", output_format])
        print_timeout = str(settings.get("print_timeout") or "").strip()
        if print_timeout:
            command.extend(["--print-timeout", print_timeout])
        if approval.get("dangerously_skip_permissions", True):
            command.append("--dangerously-skip-permissions")
        include_directories = settings.get("include_directories")
        if include_directories:
            root = workspace_root
            paths = [str(root)] if include_directories is True else include_directories
            if isinstance(paths, (str, os.PathLike)):
                paths = [paths]
            for path in paths:
                expanded = Path(os.path.expanduser(str(path)))
                command.extend(["--add-dir", str(expanded if expanded.is_absolute() else root / expanded)])
        if request.task_id:
            # AGY >= 1.2.6 gives unfinished commands only five seconds after
            # the agent stops. Load its native Stop hook from this immutable
            # runtime, including when the task worktree predates the repair.
            completion_hooks = Path(__file__).resolve().parents[1] / "antigravity"
            command.extend(["--add-dir", str(completion_hooks)])
        command.extend(["--prompt", request.message])

        base_env = dict(os.environ)
        spawn_env: dict[str, str] = dict(base_env)
        spawn_env.update(delivery_runtime_env(self.config, request.metadata))
        spawn_env.update(_provider_env(self.config, provider_id))
        preserve_github_cli_auth_env(spawn_env, base_env)
        spawn_env["AI_NAME"] = display_name
        spawn_env["ORCH_AGENT_ID"] = request.agent_id
        spawn_env["ORCH_PROVIDER"] = provider_id
        if rotation_slot is not None:
            spawn_env["ORCH_MODEL_ROTATION_SLOT"] = rotation_slot
        home = _antigravity_home(self.config, provider_id)
        _apply_provider_home(spawn_env, home, base_env)
        if request.task_id:
            spawn_env["ORCH_TASK_ID"] = request.task_id
        if request.reason:
            spawn_env["ORCH_REASON"] = request.reason

        run_id = new_runtime_id(provider_id)
        log_path = runtime_log_path(provider_id, request.agent_id, config=self.config)
        # `agy --output-format stream-json` only surfaces opaque `error_message`
        # step updates on stdout when a request fails mid-turn (the CLI keeps
        # retrying internally), so the actual provider-native error body (for
        # example a RESOURCE_EXHAUSTED/429 quota error) never reaches the
        # worker's stdout log. The CLI's own `--log-file` still records it;
        # bind one to this exact invocation so failure observation can read it.
        native_log_path = runtime_log_path(f"{provider_id}-native", request.agent_id, config=self.config)
        native_log_path.parent.mkdir(parents=True, exist_ok=True)
        command.extend(["--log-file", str(native_log_path)])
        runtime_paths = worker_runtime_paths(self.config, run_id)
        process, _ = spawn_background_process(
            command,
            cwd=workspace_root,
            log_path=log_path,
            env=spawn_env,
            run_id=run_id,
            heartbeat_path=runtime_paths["heartbeat_path"],
            status_path=runtime_paths["status_path"],
        )

        return DeliveryResult(
            ok=True,
            adapter=self.name,
            mode="antigravity",
            target=display_name,
            auto_delivered=True,
            manual_confirmation_required=False,
            notes="Antigravity CLI wake-up started in the background.",
            command=command,
            log_path=str(log_path),
            pid=process.pid,
            run_id=run_id,
            metadata={
                "heartbeat_path": str(runtime_paths["heartbeat_path"]),
                "runner_status_path": str(runtime_paths["status_path"]),
                "native_log_path": str(native_log_path),
            },
        )
