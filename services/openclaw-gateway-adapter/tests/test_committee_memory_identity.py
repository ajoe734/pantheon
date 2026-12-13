"""The panel fallback memory read presents the adapter's own issued identity (RC2, 2026-12-10)."""
from __future__ import annotations

import socket
import threading
import time
import urllib.error

import pytest

import consultation_provider as cp
from services.memory import main as memory_main
from services.memory.institutional_memory_store import InstitutionalMemoryStore
from services.memory.persona_memory_store import PersonaMemoryStore
from services.memory.test_main import JWT_SECRET, _make_jwt

TENANT = "tenant-alpha"
ADAPTER_ID = "openclaw-persona-sync"


def _serve(app):
    import uvicorn

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.05)
    assert server.started
    return server, thread, port


@pytest.fixture
def memory_url(monkeypatch):
    stores = (InstitutionalMemoryStore(), PersonaMemoryStore())
    monkeypatch.setattr(memory_main, "_store", lambda: stores[0])
    monkeypatch.setattr(memory_main, "_persona_store", lambda: stores[1])
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_RUNTIME_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_MEMORY_JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("PANTHEON_MEMORY_AUTHZ_MODE", "local")
    server, thread, port = _serve(memory_main.app)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def _hosted_env(monkeypatch, tmp_path, url):
    """Hosted shape: shared variable holds the persona-svc write principal; adapter has its own file."""
    persona_svc = _make_jwt(sub="persona-svc", tenant_id=TENANT, roles=["persona-svc"])
    own = _make_jwt(sub=ADAPTER_ID, tenant_id=TENANT, roles=["persona_memory_reader"])
    token_file = tmp_path / "adapter.token"
    token_file.write_text(own)
    token_file.chmod(0o600)
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN", persona_svc)
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN_FILE", "")
    monkeypatch.setenv("PANTHEON_MEMORY_ACTOR_ID", "persona-svc")
    monkeypatch.setenv("PANTHEON_MEMORY_ACTOR_ROLES", "persona-svc")
    monkeypatch.setenv("OPENCLAW_ADAPTER_MEMORY_TOKEN_FILE", str(token_file))
    monkeypatch.setenv("PANTHEON_OPENCLAW_MEMORY_ACTOR_ID", ADAPTER_ID)
    monkeypatch.setenv("PANTHEON_OPENCLAW_MEMORY_ACTOR_ROLES", "persona_memory_reader")
    monkeypatch.setenv("PANTHEON_MEMORY_API_URL", url)
    return token_file


def test_adapter_file_beats_shared_persona_svc_token_on_real_memory_app(memory_url, monkeypatch, tmp_path):
    _hosted_env(monkeypatch, tmp_path, memory_url)
    body = cp._default_committee_memory_fetcher(TENANT, "persona-alpha", "s1", "momentum")
    assert isinstance(body, dict) and "hits" in body


def test_without_adapter_file_the_shared_identity_is_used(memory_url, monkeypatch, tmp_path):
    _hosted_env(monkeypatch, tmp_path, memory_url)
    monkeypatch.delenv("OPENCLAW_ADAPTER_MEMORY_TOKEN_FILE")
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN", _make_jwt(sub="memory-operator-1", tenant_id=TENANT, roles=["operator"]))
    monkeypatch.setenv("PANTHEON_MEMORY_ACTOR_ID", "memory-operator-1")
    monkeypatch.setenv("PANTHEON_MEMORY_ACTOR_ROLES", "operator")
    assert isinstance(cp._default_committee_memory_fetcher(TENANT, "persona-alpha", "s1", "momentum"), dict)


def test_file_read_per_call_and_unreadable_file_never_falls_back(memory_url, monkeypatch, tmp_path):
    token_file = _hosted_env(monkeypatch, tmp_path, memory_url)
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN", _make_jwt(sub=ADAPTER_ID, tenant_id=TENANT, roles=["persona_memory_reader"]))
    good = token_file.read_text()
    token_file.write_text("x" * 10)
    with pytest.raises(urllib.error.HTTPError):
        cp._default_committee_memory_fetcher(TENANT, "persona-alpha", "s1", "momentum")
    token_file.write_text(good)
    cp._default_committee_memory_fetcher(TENANT, "persona-alpha", "s1", "momentum")
    token_file.unlink()
    with pytest.raises(RuntimeError):
        cp._default_committee_memory_fetcher(TENANT, "persona-alpha", "s1", "momentum")


def test_refusal_suffix_is_bounded_and_leaks_nothing():
    import io
    import json

    secret = "secret-claim-value"
    body = json.dumps({"detail": f"Verified JWT does not match actor {secret}"}).encode()
    err = urllib.error.HTTPError("http://memory.invalid/x?token=abc", 403, "Forbidden", {}, io.BytesIO(body))
    out = cp._committee_memory_refusal_suffix(err)
    assert out == ": memory_http_403_identity_mismatch"
    assert secret not in out and "memory.invalid" not in out
    assert cp._committee_memory_refusal_suffix(ValueError("x")) == ""


def test_persona_private_never_reaches_panel_memory():
    retrieval = {"hits": [{"type": "persona", "entry": {"tenant_id": TENANT, "persona_id": "persona-alpha",
                                                       "relevance_scope": "persona_private", "memory_id": "m1",
                                                       "content": "private"}}]}
    assert cp.committee_visible_memory(retrieval, "persona-alpha", TENANT) == []
