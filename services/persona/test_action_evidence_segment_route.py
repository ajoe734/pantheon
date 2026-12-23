"""The action-evidence-segment route with its default reader (no injected ``action_evidence_reader``)."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from services.persona import persona_cycle_controller
from services.persona.write_owner import (
    CreatePersonaRequest,
    PersistentCapabilitySnapshotOwner,
    PersistentPersonaOwner,
    create_app,
)
from services.runtime_auth_inbound import encode_jwt_hs256

_SECRET = "action-evidence-route-test-secret-32b"
_BODY = "research note body " * 10


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("PERSONA_AUTH_MODE", "strict")
    monkeypatch.setenv("PERSONA_JWT_SECRET", _SECRET)
    monkeypatch.setenv("PANTHEON_RESEARCH_API_URL", "http://research.test")
    monkeypatch.setenv("PANTHEON_RESEARCH_SERVICE_TOKEN", "research-token")
    monkeypatch.delenv("PANTHEON_RESEARCH_SERVICE_TOKEN_FILE", raising=False)
    owner = PersistentPersonaOwner.from_json_path(tmp_path / "personas.json")
    owner.create(CreatePersonaRequest(
        actor_id="test-actor", persona_id="persona-alpha", name="Alpha",
        mandate="TW equity", tenant_id="tenant-alpha",
    ))
    capabilities = PersistentCapabilitySnapshotOwner.from_json_path(tmp_path / "capabilities.json")
    return TestClient(create_app(owner=owner, capability_owner=capabilities))


def test_default_reader_returns_segment_of_attached_research_note(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    records = {
        "http://research.test/api/research/tickets/ticket-1": {
            "ticket_id": "ticket-1", "tenant_id": "tenant-alpha", "owner": "persona-alpha", "revision": 3,
            "evidence_refs": [{"kind": "research_note", "artifact_id": "note-1"}],
        },
        "http://research.test/api/research/notes/note-1": {
            "body": _BODY, "_meeting_digest": "digest-1",
            "_meeting_binding": {"tenant_id": "tenant-alpha", "ticket_id": "ticket-1"},
        },
    }
    requested: list[str] = []

    def fake_urlopen(request, timeout=None):
        requested.append(request.full_url)
        assert request.get_method() == "GET"
        assert request.get_header("Authorization") == "Bearer research-token"
        assert request.get_header("X-tenant-id") == "tenant-alpha"
        return io.BytesIO(json.dumps({"data": records[request.full_url]}).encode())

    monkeypatch.setattr(persona_cycle_controller, "urlopen", fake_urlopen)
    token = encode_jwt_hs256(
        {"sub": "openclaw-broker", "tenant_id": "tenant-alpha", "roles": ["viewer"], "exp": 4102444800},
        secret=_SECRET,
    )

    response = client.post(
        "/api/personas/persona-alpha/action-evidence-segment",
        json={"ticket_id": "ticket-1", "kind": "research_note", "artifact_id": "note-1", "max_bytes": 64},
        headers={"Authorization": f"Bearer {token}", "X-Tenant-Id": "tenant-alpha"},
    )

    assert response.status_code == 200, response.text
    segment = response.json()
    assert (segment["ticket_id"], segment["revision"], segment["artifact_id"], segment["checksum"]) == (
        "ticket-1", 3, "note-1", "digest-1")
    assert segment["excerpt"] == _BODY[:64]
    assert requested == list(records)
