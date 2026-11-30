"""Additive capability publication covers policy sources that have never run."""
import json
from dataclasses import replace

from collector_stack.bundle import BundleWriter
from collector_stack.config import load_collector_config


def test_status_includes_all_policy_sources_and_never_exposes_credentials(tmp_path, monkeypatch):
    config = load_collector_config(env={})
    for key in ("YOUTUBE_DATA_API_KEY", "YOUTUBE_DATA_API_KEY_FILE", "GEMINI_API_KEY", "GEMINI_API_KEY_FILE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("COLLECTOR_SCHEDULED_SOURCE_IDS", "collector-tw-twse-t86")
    writer = BundleWriter(tmp_path, policies=config.sources)
    status = writer.update_host_status(source_id="collector-tw-twse-t86", status="complete",
                                      last_run_at="2026-11-13T09:00:00Z", last_run_id="run1")
    assert set(status["sources"]) == set(config.sources)
    dgbas = status["sources"]["collector-tw-macro-dgbas"]
    assert dgbas["offered"] is False and "403" in dgbas["offered_reason"]
    youtube = status["sources"]["collector-youtube-finance"]
    assert youtube["policy_enabled"] is True and youtube["offered"] is False
    assert "missing_credential:YOUTUBE_DATA_API_KEY" in youtube["offered_reason"]
    assert "no_timer" in youtube["offered_reason"] and youtube["last_run_at"] is None
    assert status["sources"]["collector-tw-twse-t86"]["offered"] is True
    assert json.loads((tmp_path / "bundles/status.json").read_text()) == status
    # The same source becomes offered from host evidence without editing a hosted list.
    monkeypatch.setenv("YOUTUBE_DATA_API_KEY", "test-secret-never-published")
    monkeypatch.setenv("COLLECTOR_SCHEDULED_SOURCE_IDS", "collector-tw-twse-t86,collector-youtube-finance")
    refreshed = writer.update_host_status(source_id="collector-tw-twse-t86", status="complete",
                                         last_run_at="2026-11-13T09:01:00Z", last_run_id="run2")
    assert refreshed["sources"]["collector-youtube-finance"]["offered"] is True
    assert "test-secret-never-published" not in json.dumps(refreshed)
    assert refreshed["sources"]["collector-tw-macro-dgbas"]["offered"] is False


def test_offering_checks_secret_file_and_preserves_legacy_status_fields(tmp_path, monkeypatch):
    config = load_collector_config(env={})
    key = tmp_path / "youtube-key"
    key.write_text("file-secret")
    policy = config.sources["collector-youtube-finance"]
    assert policy.offering({"YOUTUBE_DATA_API_KEY_FILE": str(key)})["offered"] is True
    assert policy.offering({"YOUTUBE_DATA_API_KEY_FILE": str(tmp_path / "missing")})["offered"] is False
    writer = BundleWriter(tmp_path, policies={policy.source_id: replace(policy, enabled=False)})
    payload = writer.update_host_status(source_id=policy.source_id, status="complete",
                                       last_run_at="2026-11-13T09:00:00Z", last_run_id="run1")
    entry = payload["sources"][policy.source_id]
    assert entry["status"] == "complete" and entry["last_run_id"] == "run1"
    assert entry["offered"] is False  # old success cannot override current capability


# --- Compose transport of the optional timer inventory into the real worker -------------------------------
import os
import shutil
import subprocess
from pathlib import Path

import pytest

COLLECTOR_DIR = Path(__file__).resolve().parents[1]
INVENTORY = "COLLECTOR_SCHEDULED_SOURCE_IDS"


def _render(tmp_path, inventory_line):
    """Render the real compose file offline (no containers, no build) with placeholder values only."""
    if shutil.which("docker") is None or subprocess.run(
        ["docker", "compose", "version"], capture_output=True, timeout=30
    ).returncode != 0:
        pytest.skip("docker compose CLI not available for offline render")
    env_file = tmp_path / "render.env"
    lines = ["COLLECTOR_BUNDLE_TOKEN=placeholder-not-a-token", f"COLLECTOR_DATA_ROOT={tmp_path}/data",
             f"COLLECTOR_SECRETS_DIR={tmp_path}/secrets"]
    if inventory_line is not None:
        lines.append(inventory_line)
    env_file.write_text("\n".join(lines) + "\n")
    clean_env = {k: v for k, v in os.environ.items() if not k.startswith("COLLECTOR_")}
    result = subprocess.run(
        ["docker", "compose", "--project-directory", str(COLLECTOR_DIR), "-f", str(COLLECTOR_DIR / "docker-compose.yml"),
         "--env-file", str(env_file), "config", "--format", "json"],
        env=clean_env, capture_output=True, text=True, timeout=60, check=True,
    )
    return json.loads(result.stdout)["services"]


def _container_env(service):
    # A null value is not set in the container (Compose pass-through of an unset variable).
    return {k: v for k, v in service["environment"].items() if v is not None}


def test_compose_passes_explicit_inventory_to_real_worker(tmp_path):
    services = _render(tmp_path, f"{INVENTORY}=collector-tw-twse-t86")
    worker_env = _container_env(services["collector-worker"])
    assert worker_env[INVENTORY] == "collector-tw-twse-t86"
    assert INVENTORY not in services["bundle-server"]["environment"]
    assert INVENTORY not in services["rsshub"]["environment"]
    config = load_collector_config(env={})
    included = config.sources["collector-tw-twse-t86"].offering(worker_env)
    assert included["timer_enabled"] is True and included["offered"] is True
    for sid, policy in config.sources.items():
        if sid != "collector-tw-twse-t86" and policy.enabled:
            omitted = policy.offering(worker_env)
            assert omitted["timer_enabled"] is False and "no_timer" in omitted["offered_reason"]
    # Transport only: no privilege or command change on the worker.
    worker = services["collector-worker"]
    assert worker["security_opt"] == ["no-new-privileges:true"] and "ports" not in worker


def test_unset_inventory_keeps_legacy_unknown(tmp_path):
    worker_env = _container_env(_render(tmp_path, None)["collector-worker"])
    assert INVENTORY not in worker_env  # never defaulted to an authoritative empty inventory
    config = load_collector_config(env={})
    for policy in config.sources.values():
        offering = policy.offering(worker_env)
        assert offering["timer_enabled"] is None
        assert "no_timer" not in (offering["offered_reason"] or "")
    assert config.sources["collector-tw-twse-t86"].offering(worker_env)["offered"] is True


@pytest.mark.parametrize("inventory_value", ["", "   ", " , ,"])
def test_blank_inventory_keeps_legacy_unknown_offering(tmp_path, inventory_value):
    # An operator-written blank/whitespace line is transported verbatim but is not an authoritative
    # inventory: the effective offering must equal the unset case, never no_timer for every source.
    worker_env = _container_env(_render(tmp_path, f"{INVENTORY}={inventory_value}")["collector-worker"])
    assert INVENTORY in worker_env and worker_env[INVENTORY].strip(" ,") == ""
    config = load_collector_config(env={})
    for sid, policy in config.sources.items():
        offering = policy.offering(worker_env)
        assert offering["timer_enabled"] is None, sid
        assert "no_timer" not in (offering["offered_reason"] or ""), sid
        assert offering == policy.offering({k: v for k, v in worker_env.items() if k != INVENTORY}), sid
    t86 = config.sources["collector-tw-twse-t86"].offering(worker_env)
    assert t86 == {"offered": True, "offered_reason": None, "policy_enabled": True, "timer_enabled": None}


def test_explicit_inventory_ids_are_trimmed_and_authoritative(tmp_path):
    raw = " collector-tw-twse-t86 , ,collector-tw-tpex-price-history "
    worker_env = _container_env(_render(tmp_path, f"{INVENTORY}={raw}")["collector-worker"])
    config = load_collector_config(env={})
    t86 = config.sources["collector-tw-twse-t86"].offering(worker_env)
    assert t86 == {"offered": True, "offered_reason": None, "policy_enabled": True, "timer_enabled": True}
    assert config.sources["collector-tw-tpex-price-history"].offering(worker_env)["timer_enabled"] is True
    for sid, policy in config.sources.items():
        if sid in {"collector-tw-twse-t86", "collector-tw-tpex-price-history"} or not policy.enabled:
            continue
        omitted = policy.offering(worker_env)
        assert omitted["offered"] is False and omitted["timer_enabled"] is False
        assert "no_timer" in omitted["offered_reason"], sid
