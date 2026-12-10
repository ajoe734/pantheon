"""Read-only openclaw queries are served from mounted openclaw.json; writes always hit the CLI."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ADAPTER_DIR = Path(__file__).resolve().parent
ROOT = ADAPTER_DIR.parents[1]
for entry in (str(ROOT), str(ADAPTER_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

import main as adapter_main  # noqa: E402

CONFIG = {
    "agents": {
        "list": [{"id": "main"}, {"id": "persona-x", "model": "a/b"}],
        "defaults": {"model": {"primary": "a/b"}, "models": {"a/b": {}}},
    },
    "tools": {"toolSearch": {"enabled": True}},
}


@pytest.fixture
def state_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(adapter_main, "_OPENCLAW_AGENT_STATE_DIR", tmp_path)
    return tmp_path


def _write(state_dir, cfg):
    (state_dir / "openclaw.json").write_text(
        cfg if isinstance(cfg, str) else json.dumps(cfg), encoding="utf-8"
    )


@pytest.fixture
def no_subprocess(monkeypatch):
    calls = []

    def fake_run(args, **kwargs):
        calls.append(list(args))
        return subprocess.CompletedProcess(args, 0, stdout="CLI", stderr="")

    monkeypatch.setattr(adapter_main.subprocess, "run", fake_run)
    return calls


def test_agents_list_served_directly(state_dir, no_subprocess):
    _write(state_dir, CONFIG)
    proc = adapter_main._gateway_state_agent_runner(["openclaw", "agents", "list", "--json"])
    assert json.loads(proc.stdout) == {"agents": CONFIG["agents"]["list"]}
    assert no_subprocess == []


@pytest.mark.parametrize(
    "path,expected",
    [
        ("agents.list", CONFIG["agents"]["list"]),
        ("agents.defaults.model", CONFIG["agents"]["defaults"]["model"]),
        ("agents.defaults.models", CONFIG["agents"]["defaults"]["models"]),
        ("tools.toolSearch", CONFIG["tools"]["toolSearch"]),
    ],
)
def test_config_get_allowed_paths_served_directly(state_dir, no_subprocess, path, expected):
    _write(state_dir, CONFIG)
    proc = adapter_main._gateway_state_agent_runner(["openclaw", "config", "get", path, "--json"])
    assert proc.returncode == 0 and json.loads(proc.stdout) == expected
    assert no_subprocess == []


@pytest.mark.parametrize(
    "args",
    [
        ["openclaw", "config", "get", "gateway.auth", "--json"],
        ["openclaw", "config", "set", "agents.list", "[]", "--json"],
        ["openclaw", "agents", "add", "persona-x"],
        ["openclaw", "agents", "set-identity", "--agent", "persona-x", "--name", "N"],
    ],
)
def test_other_commands_fall_through_to_subprocess(state_dir, no_subprocess, args):
    _write(state_dir, CONFIG)
    proc = adapter_main._gateway_state_agent_runner(args)
    assert proc.stdout == "CLI"
    assert no_subprocess == [args]


@pytest.mark.parametrize(
    "cfg",
    [
        None,
        "{not json",
        {"$include": "x.json"},
        {"agents": {"list": [{"id": "${SECRET}"}]}},
        {"agents": {"list": []}},  # missing defaults / toolSearch exercised below
    ],
)
def test_unsafe_or_missing_source_falls_back(state_dir, no_subprocess, cfg):
    if cfg is not None:
        _write(state_dir, cfg)
    args = ["openclaw", "config", "get", "tools.toolSearch", "--json"]
    assert adapter_main._gateway_state_agent_runner(args).stdout == "CLI"
    args2 = ["openclaw", "agents", "list", "--json"]
    if cfg is None or cfg == "{not json" or "$include" in cfg or "${" in json.dumps(cfg):
        assert adapter_main._gateway_state_agent_runner(args2).stdout == "CLI"
